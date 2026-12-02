import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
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
from pyracast.forecasts.timing import on_update_clock, update_timing
from pyracast.openmeteo.access import Mode, configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    MountingType,
    Plant,
    PlantConfiguration,
    PlantMethodFacts,
)
from pyracast.provider_retry import next_retry_at
from pyracast.regions.models import Region

from . import issue
from .assemble import slot_day
from .fetching import FetchBudgetError, Fetches
from .gate import DAY
from .inputs import WeatherSite, dated_facts, plant_facts_from_recorded_site, prepare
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
        timing = update_timing(region, CollectionSchedule.objects.filter(region=region).first())
        if timing is None:
            return None
        if not on_update_clock(job.slot_at, timing, region.timezone):
            job.status = SlotStatus.STALE
            job.last_error = "schedule_changed"
            job.finished_at = now
            release(job)
            job.save(
                update_fields=(
                    "status",
                    "last_error",
                    "finished_at",
                    "lease_token",
                    "lease_expires_at",
                )
            )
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


def _held_issues(job: MethodSlotJob) -> list[MethodIssue]:
    return list(
        MethodIssue.objects.filter(
            plant_id=job.plant_id, slot_at=job.slot_at, origin=MethodIssueOrigin.LIVE
        )
        .only("target_date", "inputs")
        .order_by("target_date", "version")
    )


def _store(lease: Lease, rows: list[MethodIssue]) -> bool:
    with transaction.atomic():
        job = lease.scope.lock()
        if job is None or not owns(job, lease.token, SlotStatus.RUNNING, timezone.now()):
            return False
        MethodIssue.objects.bulk_create(rows)
        return True


def _compute_start(elapsed: Callable[[], float]) -> float:
    started = elapsed()
    if started >= TIME_LIMIT.total_seconds() - COMPUTE_RESERVE:
        raise FetchBudgetError
    return started


def _day_ahead(lease: Lease, elapsed: Callable[[], float]) -> Fetches | None:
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
        return None
    site = WeatherSite(plant, facts, lease.job.slot_at, access.mode)
    configuration = lease.configuration
    if lease.recovery:
        _fail(lease, site, MethodIssueStatus.ATTEMPTS_EXHAUSTED, {})
        return None
    refused = refusal(configuration, facts)
    if refused is not None:
        _fail(lease, site, refused, {})
        return None
    configuration = cast(PlantConfiguration, configuration)

    fetches = Fetches(access, site, elapsed, final)
    try:
        fetches.run()
        as_of = timezone.now()
        compute_started = _compute_start(elapsed)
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
        rows = issue.compute_rows(
            site, configuration, prepared, lambda: elapsed() - compute_started
        )
        if all(row.status == MethodIssueStatus.METHOD_ERROR for row in rows):
            today = slot_day(site.slot, plant.timezone)
            rows.extend(
                issue.failure_rows(
                    site,
                    configuration,
                    MethodIssueStatus.METHOD_ERROR,
                    fetches.outcomes,
                    days=(today,),
                )
            )
            _finish(lease, SlotStatus.SUCCEEDED, rows=rows)
        elif _store(lease, rows):
            return fetches
    return None


def _same_day(
    lease: Lease, previous: Fetches | MethodIssue, elapsed: Callable[[], float]
) -> list[MethodIssue]:
    facts = lease.facts
    outcomes: dict[str, str]
    if isinstance(previous, MethodIssue):
        plant = plant_facts_from_recorded_site(previous.inputs["site"], facts)
        site = WeatherSite(plant, facts, lease.job.slot_at, Mode.PAID)
        today = previous.target_date - DAY
        outcomes = previous.inputs["provider_outcomes"].copy()
        fetches = None
    else:
        site = previous.site
        today = slot_day(site.slot, site.plant.timezone)
        outcomes = previous.outcomes.copy()
        fetches = previous
    status = MethodIssueStatus.ATTEMPTS_EXHAUSTED
    try:
        if fetches is None:
            access = configured_access()
            site = replace(site, mode=access.mode)
            fetches = Fetches(access, site, elapsed, False, outcomes)
        else:
            fetches = replace(fetches, outcomes=outcomes, final_attempt=False)
        if not lease.recovery:
            _compute_start(elapsed)
            fetches.run_target(today)
            as_of = timezone.now()
            compute_started = _compute_start(elapsed)
            prepared = prepare(site, as_of, outcomes, target_days=(today,))
            return issue.compute_rows(
                site,
                cast(PlantConfiguration, lease.configuration),
                prepared,
                lambda: elapsed() - compute_started,
            )
    except (OpenMeteoError, FetchBudgetError) as error:
        if isinstance(error, OpenMeteoError) and fetches is None:
            outcomes["access"] = error.code
    except Exception as error:
        log_failure(logger, "method_same_day_failed", error, plant_id=facts.plant_id)
        status = MethodIssueStatus.METHOD_ERROR
    return issue.failure_rows(site, lease.configuration, status, outcomes, days=(today,))


def _deliver(lease: Lease, elapsed: Callable[[], float]) -> None:
    held_issues = _held_issues(lease.job)
    if len({row.target_date for row in held_issues}) == 3:
        _finish(lease, SlotStatus.SUCCEEDED)
        return
    previous = held_issues[0] if held_issues else _day_ahead(lease, elapsed)
    if previous is not None:
        _finish(lease, SlotStatus.SUCCEEDED, rows=_same_day(lease, previous, elapsed))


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
