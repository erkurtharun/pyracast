from datetime import UTC, datetime, timedelta

from django.db.models import Q

from pyracast.background.deadlines import ACTORS, DISPATCH_RESERVATION
from pyracast.background.lease import holding
from pyracast.forecasts.jobs.ready import ready_jobs
from pyracast.forecasts.models import CollectionEndpoint, CollectionJob, CollectionJobStatus
from pyracast.metering.jobs import due_epias_jobs
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasJobStatus,
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_discovery import actionable_discovery
from pyracast.metering.official_schedule_gate import PLAN_JOB_MODELS, shared_provider_pause_until
from pyracast.metering.official_schedule_runtime import actionable_official_collection
from pyracast.metering.official_schedule_scheduler import days_begun
from pyracast.plants.models import CalibrationRun, CalibrationStatus
from pyracast.plants.training import pending_calibration_ids
from pyracast.update_clock import MORNING_UTC

from .models import MethodSlotJob, SlotStatus
from .scheduler import due_slot_jobs

QUIET_BEFORE = timedelta(minutes=10)
QUIET_AFTER = timedelta(minutes=30)
LIVE_WORK_LOOKAHEAD = ACTORS["compute_retrospective_unit"].longest_run


def update_times(now: datetime, *, through: datetime | None = None) -> tuple[datetime, ...]:
    today = now.astimezone(UTC).date()
    last = (through or now).astimezone(UTC).date()
    return tuple(
        datetime.combine(today + timedelta(days=offset), MORNING_UTC)
        for offset in range(-1, (last - today).days + 2)
    )


def in_update_window(now: datetime) -> bool:
    return any(slot - QUIET_BEFORE <= now <= slot + QUIET_AFTER for slot in update_times(now))


def update_windows(now: datetime, horizon: timedelta) -> tuple[tuple[datetime, datetime], ...]:
    end = now + horizon
    windows: list[tuple[datetime, datetime]] = []
    for slot in update_times(now, through=end):
        first, last = max(now, slot - QUIET_BEFORE), min(end, slot + QUIET_AFTER)
        if first <= last:
            windows.append((first, last))
    return tuple(windows)


def _official_schedule_work(now: datetime) -> bool:
    if any(
        model.objects.filter(holding(EpiasJobStatus.RUNNING, now)).exists()
        for model in PLAN_JOB_MODELS
    ):
        return True
    if shared_provider_pause_until(now) > now:
        return False
    published = Q(
        status=EpiasJobStatus.PENDING,
        available_at__lte=now,
        dispatched_at__gt=now - DISPATCH_RESERVATION,
    )
    return (
        OfficialScheduleJob.objects.filter(published, days_begun(now)).exists()
        or ScheduleDiscoveryJob.objects.filter(published).exists()
        or actionable_discovery(now)
        or actionable_official_collection(now)
    )


def live_work_open(now: datetime) -> bool:
    lookahead = now + LIVE_WORK_LOOKAHEAD
    return (
        MethodSlotJob.objects.filter(
            holding(SlotStatus.RUNNING, now)
            | Q(pk__in=due_slot_jobs(now).values("pk"))
            | Q(pk__in=due_slot_jobs(lookahead).values("pk"))
        ).exists()
        or CollectionJob.objects.filter(
            holding(CollectionJobStatus.RUNNING, now)
            | Q(pk__in=ready_jobs(now).values("pk"))
            | Q(pk__in=ready_jobs(lookahead).values("pk")),
            endpoint=CollectionEndpoint.FORECASTS,
        ).exists()
        or EpiasCollectionJob.objects.filter(background=False)
        .filter(
            holding(EpiasJobStatus.RUNNING, now)
            | Q(pk__in=due_epias_jobs(now).values("pk"))
            | Q(pk__in=due_epias_jobs(lookahead).values("pk"))
        )
        .exists()
        or _official_schedule_work(now)
        or bool(pending_calibration_ids(now, limit=1))
        or bool(pending_calibration_ids(lookahead, limit=1))
        or CalibrationRun.objects.filter(holding(CalibrationStatus.RUNNING, now)).exists()
    )


def live_priority(now: datetime) -> bool:
    return in_update_window(now) or live_work_open(now)
