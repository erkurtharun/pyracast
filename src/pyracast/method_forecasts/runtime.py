import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import cast
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from pyracast.accounts.models import Tenant
from pyracast.background.claims import claim_unless_contended
from pyracast.background.deadlines import LEASE, TIME_LIMIT
from pyracast.background.failures import log_failure
from pyracast.background.lease import held, owns, release, take
from pyracast.background.retry_policy import METHOD_ISSUE
from pyracast.forecast_method.contract import PlantFacts, Site
from pyracast.forecasts.models import CollectionSchedule
from pyracast.forecasts.scheduler import Collecting, collection_gate
from pyracast.openmeteo.access import Mode, configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueStatus,
    MountingType,
    Plant,
    PlantConfiguration,
    PlantMethodFacts,
)
from pyracast.provider_retry import next_retry_at
from pyracast.regions.models import Region

from . import issue
from .fetching import FetchBudgetError, Fetches
from .inputs import WeatherSite, dated_facts, prepare
from .models import MethodSlotJob, SlotStatus
from .scheduler import WAITING

logger = logging.getLogger(__name__)
COMPUTE_RESERVE = 120.0


def lock_plant(
    tenant_id: int, region_id: int, plant_id: int, *, nowait: bool = False
) -> Plant | None:
    Tenant.objects.select_for_update(nowait=nowait).get(pk=tenant_id)
    region = Region.objects.active().select_for_update(nowait=nowait).filter(pk=region_id).first()
    if region is None:
        return None
    plant = Plant.objects.select_for_update(nowait=nowait).get(pk=plant_id)
    plant.region = region
    return plant


def plant_facts(region: Region, facts: PlantMethodFacts) -> PlantFacts:
    return PlantFacts(
        Site(region.latitude, region.longitude, facts.altitude_m),
        region.timezone,
        dated_facts(facts),
    )


def refusal(
    configuration: PlantConfiguration | None, facts: PlantMethodFacts
) -> MethodIssueStatus | None:
    if configuration is None:
        return MethodIssueStatus.NO_CONFIGURATION
    if configuration.mounting_type != MountingType.TRACKING:
        return MethodIssueStatus.UNSUPPORTED_MOUNTING
    if not facts.facts or dated_facts(facts)[0].first_day > facts.history_from:
        return MethodIssueStatus.FACTS_INCOMPLETE
    return None


@dataclass(frozen=True)
class Scope:
    job_id: int
    plant_id: int
    region_id: int
    tenant_id: int

    def lock(self) -> MethodSlotJob | None:
        plant = lock_plant(self.tenant_id, self.region_id, self.plant_id)
        if plant is None:
            return None
        job = MethodSlotJob.objects.select_for_update().get(pk=self.job_id)
        job.plant = plant
        return job


@dataclass(frozen=True)
class Lease:
    scope: Scope
    job: MethodSlotJob
    facts: PlantMethodFacts
    configuration: PlantConfiguration | None
    token: UUID
    recovery: bool


def _claim(scope: Scope) -> Lease | None:
    with transaction.atomic():
        job = scope.lock()
        now = timezone.now()
        if (
            job is None
            or job.status not in (*WAITING, SlotStatus.RUNNING)
            or job.available_at > now
            or held(job, SlotStatus.RUNNING, now)
        ):
            return None
        region = job.plant.region
        if not isinstance(
            collection_gate(region, CollectionSchedule.objects.filter(region=region).first()),
            Collecting,
        ):
            return None
        facts = (
            PlantMethodFacts.objects.filter(plant_id=job.plant_id, recorded_at__lte=job.slot_at)
            .order_by("-revision")
            .first()
        )
        if facts is None:
            return None
        facts.plant = job.plant
        configuration = (
            PlantConfiguration.objects.filter(
                plant_id=job.plant_id,
                created_at__lte=job.slot_at,
            )
            .select_related("binding")
            .order_by("-revision")
            .first()
        )
        recovery = METHOD_ISSUE.exhausted(job.attempts)
        token = take(job, SlotStatus.RUNNING, now, LEASE)
        if recovery:
            job.attempts -= 1
        job.save(update_fields=("status", "attempts", "lease_token", "lease_expires_at"))
        return Lease(scope, job, facts, configuration, token, recovery)


def _finish(
    lease: Lease,
    status: SlotStatus,
    error: str = "",
    *,
    rows: list[MethodIssue] | None = None,
    retry_after: int | None = None,
) -> None:
    with transaction.atomic():
        job = lease.scope.lock()
        now = timezone.now()
        if job is None or not owns(job, lease.token, SlotStatus.RUNNING, now):
            return
        if rows:
            MethodIssue.objects.bulk_create(rows)
        job.status = status
        job.last_error = error
        release(job)
        if status == SlotStatus.RETRY:
            job.available_at = next_retry_at(now, job.attempts, retry_after)
        else:
            job.finished_at = now
        job.save(
            update_fields=(
                "status",
                "last_error",
                "lease_token",
                "lease_expires_at",
                "finished_at",
                "available_at",
            )
        )


def _fail(
    lease: Lease,
    site: WeatherSite,
    status: MethodIssueStatus,
    outcomes: dict[str, str],
) -> None:
    _finish(
        lease,
        SlotStatus.FAILED,
        status,
        rows=issue.failure_rows(site, lease.configuration, status, outcomes),
    )


def _deliver(lease: Lease, elapsed: Callable[[], float]) -> None:
    region = lease.job.plant.region
    facts = lease.facts
    plant = plant_facts(region, facts)
    final = METHOD_ISSUE.exhausted(lease.job.attempts)
    try:
        access = configured_access()
    except OpenMeteoError as error:
        if final:
            site = WeatherSite(plant, facts, lease.job.slot_at, Mode.PAID)
            _fail(lease, site, MethodIssueStatus.ATTEMPTS_EXHAUSTED, {"access": error.code})
        else:
            _finish(lease, SlotStatus.RETRY, error.code, retry_after=error.retry_after_seconds)
        return
    site = WeatherSite(plant, facts, lease.job.slot_at, access.mode)
    configuration = lease.configuration
    if lease.recovery:
        _fail(lease, site, MethodIssueStatus.ATTEMPTS_EXHAUSTED, {})
        return
    refused = refusal(configuration, facts)
    if refused is not None:
        _fail(lease, site, refused, {})
        return
    configuration = cast(PlantConfiguration, configuration)

    fetches = Fetches(access, site, elapsed, final)
    try:
        fetches.run()
        as_of = timezone.now()
        compute_started = elapsed()
        if compute_started >= TIME_LIMIT.total_seconds() - COMPUTE_RESERVE:
            raise FetchBudgetError
        prepared = prepare(site, as_of, fetches.outcomes)
    except OpenMeteoError as error:
        _finish(lease, SlotStatus.RETRY, error.code, retry_after=error.retry_after_seconds)
    except FetchBudgetError:
        if final:
            _fail(lease, site, MethodIssueStatus.ATTEMPTS_EXHAUSTED, fetches.outcomes)
        else:
            _finish(lease, SlotStatus.RETRY, "compute_budget")
    except ValueError as error:
        log_failure(logger, "method_inputs_failed", error, plant_id=facts.plant_id)
        _fail(lease, site, MethodIssueStatus.METHOD_ERROR, fetches.outcomes)
    else:
        _finish(
            lease,
            SlotStatus.SUCCEEDED,
            rows=issue.compute_rows(
                site, configuration, prepared, lambda: elapsed() - compute_started
            ),
        )


def deliver_method_issue(job_id: int, *, monotonic: Callable[[], float] = time.monotonic) -> None:
    started = monotonic()
    identity = (
        MethodSlotJob.objects.filter(pk=job_id)
        .values_list(
            "plant_id",
            "plant__region_id",
            "plant__region__tenant_id",
        )
        .first()
    )
    if identity is None or not issue.VERSIONS:
        return
    scope = Scope(job_id, *identity)
    lease = claim_unless_contended("method", job_id, partial(_claim, scope))
    if lease is not None:
        _deliver(lease, lambda: monotonic() - started)
