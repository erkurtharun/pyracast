import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from functools import partial
from typing import cast
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from pyracast.accounts.models import Tenant
from pyracast.background.claims import claim_unless_contended
from pyracast.background.deadlines import DISPATCH_POLL_SECONDS, LEASE, TIME_LIMIT
from pyracast.background.failures import log_failure
from pyracast.background.lease import held, owns, release, take
from pyracast.background.retry_policy import METHOD_ISSUE
from pyracast.forecast_method.contract import PlantFacts, Site
from pyracast.forecasts.timing import update_start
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
from pyracast.update_clock import catch_up_checks, is_morning, window_checks

from . import issue
from .assemble import horizons, slot_day
from .checking import (
    MorningCheck,
    Progress,
    checked_days,
    meter_day_complete,
    next_check,
)
from .fetching import KEY_REFUSED, FetchBudgetError, Fetches, RunCheck, RunOutcome
from .inputs import WeatherSite, dated_facts, prepare
from .models import MethodCheck, MethodSlotJob, SlotPhase, SlotStatus
from .scheduler import WAITING

logger = logging.getLogger(__name__)
COMPUTE_RESERVE = 120.0
CHECK_LAG = timedelta(seconds=DISPATCH_POLL_SECONDS)


def lock_plant(
    tenant_id: int, region_id: int, plant_id: int, *, nowait: bool = False
) -> Plant | None:
    Tenant.objects.select_for_update(nowait=nowait).get(pk=tenant_id)
    region = Region.objects.active().select_for_update(nowait=nowait).filter(pk=region_id).first()
    if region is None:
        return None
    plant = (
        Plant.objects.select_for_update(nowait=nowait).filter(pk=plant_id, region=region).first()
    )
    if plant is not None:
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
        job = MethodSlotJob.objects.select_for_update().filter(pk=self.job_id).first()
        if job is not None:
            job.plant = plant
        return job


@dataclass(frozen=True)
class Lease:
    scope: Scope
    job: MethodSlotJob
    facts: PlantMethodFacts
    configuration: PlantConfiguration | None
    token: UUID
    region_revision: int
    started_at: datetime
    check_at: datetime
    paid_check: bool
    recovery: bool

    @property
    def label(self) -> datetime:
        return self.check_at if self.job.phase == SlotPhase.CATCH_UP else self.job.slot_at

    def current(self, now: datetime) -> MethodSlotJob | None:
        job = self.scope.lock()
        if job is None or not owns(job, self.token, SlotStatus.RUNNING, now):
            return None
        region = job.plant.region
        start = update_start(region)
        if region.revision != self.region_revision or start is None or start > job.slot_at:
            _end(job, SlotStatus.STALE, now, "region_changed")
            return None
        if slot_day(job.slot_at, region.timezone) < slot_day(now, region.timezone):
            _end(job, SlotStatus.STALE, now, "superseded")
            return None
        return job


def _end(job: MethodSlotJob, status: SlotStatus, now: datetime, error: str = "") -> None:
    job.status = status
    job.last_error = error
    job.finished_at = now
    release(job)
    job.save(
        update_fields=(
            "status",
            "last_error",
            "finished_at",
            "lease_token",
            "lease_expires_at",
            "attempts",
        )
    )


def _reschedule(job: MethodSlotJob, at: datetime, phase: SlotPhase, *, error: str = "") -> None:
    job.status = SlotStatus.RETRY
    job.last_error = error
    job.phase = phase
    job.available_at = at
    release(job)
    job.save(
        update_fields=(
            "status",
            "last_error",
            "phase",
            "available_at",
            "lease_token",
            "lease_expires_at",
            "attempts",
        )
    )


def _select_check(job: MethodSlotJob, now: datetime) -> tuple[datetime, bool] | None:
    phase = SlotPhase(job.phase)
    checks = (
        window_checks(job.slot_at) if phase == SlotPhase.WINDOW else catch_up_checks(job.slot_at)
    )
    past = max((at for at in checks if at <= now), default=None)
    future = next_check(checks, now)
    interrupted = job.status == SlotStatus.RUNNING
    if past is not None and (
        job.key_refused or job.last_error or METHOD_ISSUE.exhausted(job.attempts)
    ):
        return past, False
    if (
        past is not None
        and past >= job.available_at
        and (future is not None or now <= past + CHECK_LAG)
        and not interrupted
    ):
        return past, True
    if future is not None:
        _reschedule(job, future, phase)
    elif phase == SlotPhase.WINDOW:
        return checks[-1], False
    else:
        _end(job, SlotStatus.SUCCEEDED, now)
    return None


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
        start = update_start(region)
        if start is None:
            return None
        if not is_morning(job.slot_at):
            _end(job, SlotStatus.STALE, now, "schedule_changed")
            return None
        if slot_day(job.slot_at, region.timezone) < slot_day(now, region.timezone):
            _end(job, SlotStatus.STALE, now, "superseded")
            return None
        if start > job.slot_at:
            _end(job, SlotStatus.STALE, now, "region_changed")
            return None
        facts = (
            PlantMethodFacts.objects.filter(plant_id=job.plant_id, recorded_at__lte=job.slot_at)
            .order_by("-revision")
            .first()
        )
        if facts is None or (check := _select_check(job, now)) is None:
            return None
        facts.plant = job.plant
        configuration = (
            PlantConfiguration.objects.filter(plant_id=job.plant_id, created_at__lte=job.slot_at)
            .select_related("binding")
            .order_by("-revision")
            .first()
        )
        recovery = METHOD_ISSUE.exhausted(job.attempts)
        token = take(job, SlotStatus.RUNNING, now, LEASE)
        if recovery:
            job.attempts -= 1
        job.save(update_fields=("status", "attempts", "lease_token", "lease_expires_at"))
        return Lease(
            scope, job, facts, configuration, token, region.revision, now, *check, recovery
        )


class LeaseLostError(Exception):
    pass


class ComputationError(Exception):
    pass


def _remember(lease: Lease, key_refused: bool, blocked_until: datetime | None) -> None:
    with transaction.atomic():
        job = lease.current(timezone.now())
        if job is not None:
            if key_refused:
                job.key_refused = True
                job.save(update_fields=("key_refused",))
            elif blocked_until is not None and (
                job.requests_blocked_until is None or blocked_until > job.requests_blocked_until
            ):
                job.requests_blocked_until = blocked_until
                job.save(update_fields=("requests_blocked_until",))
            return
    raise LeaseLostError


def _held_issues(job: MethodSlotJob) -> list[MethodIssue]:
    return list(
        MethodIssue.objects.filter(
            plant_id=job.plant_id, reference_at=job.slot_at, origin=MethodIssueOrigin.LIVE
        )
        .only("target_date", "slot_at", "status", "inputs", "version")
        .order_by("slot_at", "target_date", "version")
    )


def _store(lease: Lease, rows: list[MethodIssue]) -> None:
    if not rows:
        return
    with transaction.atomic():
        if lease.current(timezone.now()) is not None:
            MethodIssue.objects.bulk_create(rows)
            return
    raise LeaseLostError


def _compute_start(elapsed: Callable[[], float]) -> float:
    started = elapsed()
    if started >= TIME_LIMIT.total_seconds() - COMPUTE_RESERVE:
        raise FetchBudgetError
    return started


def _compute(
    lease: Lease,
    check: MorningCheck,
    days: tuple[date, ...],
    elapsed: Callable[[], float],
) -> list[MethodIssue]:
    if not days:
        return []
    _compute_start(elapsed)
    prepared = prepare(check.site, check.as_of, check.outcomes, target_days=days)
    started = _compute_start(elapsed)
    rows = issue.compute_rows(
        check.site,
        cast(PlantConfiguration, lease.configuration),
        prepared,
        lambda: elapsed() - started,
        label=lease.label,
    )
    if all(row.status == MethodIssueStatus.METHOD_ERROR for row in rows):
        raise ComputationError
    return [row for row in rows if check.progress.accepts(row, check.catch_up)]


def _finish(
    lease: Lease,
    check: MorningCheck,
    rows: list[MethodIssue],
    earlier: list[MethodIssue],
    meter_complete: bool,
) -> None:
    with transaction.atomic():
        now = timezone.now()
        job = lease.current(now)
        if job is None:
            return
        if rows:
            MethodIssue.objects.bulk_create(rows)
        if not MethodCheck.objects.filter(job=job, check_at=lease.check_at).exists():
            MethodCheck.objects.create(
                job=job,
                check_at=lease.check_at,
                started_at=lease.started_at,
                finished_at=now,
                runs=[run.record() for run in check.runs],
                issued=check.issued([*earlier, *rows]),
                late_days=check.late_days([*earlier, *rows]),
                meter_day_complete=meter_complete,
            )
        job.attempts -= 1
        if following := check.following(now):
            phase, at = following
            _reschedule(job, at, phase)
        else:
            _end(job, SlotStatus.SUCCEEDED, now)


def _fail(
    lease: Lease,
    site: WeatherSite,
    progress: Progress,
    status: MethodIssueStatus,
    outcomes: dict[str, str],
    *,
    error: str,
    retry: bool = False,
) -> None:
    with transaction.atomic():
        now = timezone.now()
        job = lease.current(now)
        if job is None:
            return
        if retry and not METHOD_ISSUE.exhausted(job.attempts):
            _reschedule(job, next_retry_at(now, job.attempts), SlotPhase(job.phase), error=error)
            return
        missing = tuple(
            day for day in checked_days(site) if not progress.committed(day, lease.label)
        )
        if job.phase == SlotPhase.WINDOW and missing:
            MethodIssue.objects.bulk_create(
                issue.failure_rows(
                    site,
                    lease.configuration,
                    status,
                    outcomes,
                    days=missing,
                    label=lease.label,
                )
            )
        if not retry and not lease.recovery:
            job.attempts -= 1
        _end(job, SlotStatus.FAILED, now, error)


def _deliver(lease: Lease, elapsed: Callable[[], float]) -> None:
    progress = Progress(_held_issues(lease.job))
    plant = plant_facts(lease.job.plant.region, lease.facts)
    site = WeatherSite(plant, lease.facts, lease.job.slot_at, Mode.PAID)
    errors = {"access": KEY_REFUSED} if lease.job.key_refused else {}
    if lease.recovery:
        _fail(
            lease,
            site,
            progress,
            MethodIssueStatus.ATTEMPTS_EXHAUSTED,
            errors,
            error="attempts_exhausted",
        )
        return
    if (refused := refusal(lease.configuration, lease.facts)) is not None:
        _fail(lease, site, progress, refused, errors, error=refused)
        return
    try:
        access = configured_access()
    except OpenMeteoError as error:
        _fail(
            lease,
            site,
            progress,
            MethodIssueStatus.ATTEMPTS_EXHAUSTED,
            {"access": error.code},
            error=error.code,
            retry=True,
        )
        return
    site = WeatherSite(plant, lease.facts, lease.job.slot_at, access.mode)
    fetches = Fetches(
        access,
        site,
        lease.started_at,
        elapsed,
        partial(_remember, lease),
        key_refused=lease.job.key_refused,
        blocked=(
            lease.job.requests_blocked_until is not None
            and lease.started_at < lease.job.requests_blocked_until
        ),
        paid_check=lease.paid_check,
        outcomes=errors,
    )
    try:
        _check(lease, progress, fetches, elapsed)
    except LeaseLostError:
        return
    except (FetchBudgetError, ComputationError, ValueError) as error:
        code = "compute_budget" if isinstance(error, FetchBudgetError) else "method_error"
        if isinstance(error, ValueError):
            log_failure(logger, "method_inputs_failed", error, plant_id=lease.facts.plant_id)
        status = (
            MethodIssueStatus.ATTEMPTS_EXHAUSTED
            if isinstance(error, FetchBudgetError)
            else MethodIssueStatus.METHOD_ERROR
        )
        _fail(
            lease,
            site,
            Progress(_held_issues(lease.job)),
            status,
            fetches.outcomes,
            error=code,
            retry=True,
        )


def _remember_misses(job: MethodSlotJob, runs: tuple[RunCheck, ...]) -> tuple[RunCheck, ...]:
    previous = (
        MethodCheck.objects.filter(job=job)
        .order_by("-check_at")
        .values_list("runs", flat=True)
        .first()
    )
    misses = {
        (item["member"], item["day"]): RunOutcome(item["outcome"])
        for item in previous or ()
        if item["outcome"] in (RunOutcome.REFUSED, RunOutcome.TRANSIENT, RunOutcome.BLOCKED)
    }
    return tuple(
        replace(run, outcome=misses.get((run.member.value, run.day.isoformat()), run.outcome))
        if run.outcome == RunOutcome.PARTIAL
        else run
        for run in runs
    )


def _check(
    lease: Lease,
    progress: Progress,
    fetches: Fetches,
    elapsed: Callable[[], float],
) -> None:
    site = fetches.site
    catch_up = lease.job.phase == SlotPhase.CATCH_UP
    needed = progress.needed(site, lease.label, catch_up)
    runs = fetches.run(needed)
    if not lease.paid_check:
        runs = _remember_misses(lease.job, runs)
    check = MorningCheck(
        site,
        lease.check_at,
        timezone.now(),
        progress,
        runs,
        fetches.outcomes,
        catch_up=catch_up,
        refused=fetches.key_refused,
    )
    today = slot_day(site.slot, site.plant.timezone)
    ready = check.ready(needed)
    ahead = tuple(day for day in horizons(site.slot, site.plant.timezone) if day in ready)
    earlier = _compute(lease, check, ahead, elapsed)
    _store(lease, earlier)
    rows = _compute(lease, check, (today,) if today in ready else (), elapsed)
    progress.add([*earlier, *rows])
    _finish(lease, check, rows, earlier, meter_day_complete(site))


def deliver_method_issue(job_id: int, *, monotonic: Callable[[], float] = time.monotonic) -> None:
    started = monotonic()
    identity = (
        MethodSlotJob.objects.filter(pk=job_id)
        .values_list("plant_id", "plant__region_id", "plant__region__tenant_id")
        .first()
    )
    if identity is None or not issue.VERSIONS:
        return
    scope = Scope(job_id, *identity)
    lease = claim_unless_contended("method", job_id, partial(_claim, scope))
    if lease is not None:
        _deliver(lease, lambda: monotonic() - started)
