from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Q

from pyracast.background.deadlines import ACTORS, DISPATCH_RESERVATION
from pyracast.background.lease import holding
from pyracast.forecasts.jobs.ready import ready_jobs
from pyracast.forecasts.models import CollectionEndpoint, CollectionJob, CollectionJobStatus
from pyracast.forecasts.timing import default_times
from pyracast.local_time import local_slot
from pyracast.metering.jobs import due_epias_jobs
from pyracast.metering.models import EpiasCollectionJob, EpiasJobStatus
from pyracast.plants.models import CalibrationRun, CalibrationStatus
from pyracast.plants.training import pending_calibration_ids
from pyracast.regions.models import Region, RegionStatus

from .models import MethodSlotJob, RetrospectiveUnit, SlotStatus, UnitStatus
from .scheduler import due_slot_jobs

QUIET_BEFORE = timedelta(minutes=10)
QUIET_AFTER = timedelta(minutes=45)
LIVE_WORK_LOOKAHEAD = ACTORS["compute_retrospective_unit"].longest_run


def update_times(now: datetime, *, through: datetime | None = None) -> tuple[datetime, ...]:
    schedules = (
        Region.objects.active()
        .filter(status=RegionStatus.APPROVED)
        .exclude(collectionschedule__enabled=False)
        .values_list("timezone", "collectionschedule__times")
    )
    updates: list[datetime] = []
    for timezone_name, times in schedules:
        zone = ZoneInfo(timezone_name)
        today = now.astimezone(zone).date()
        last = (through or now).astimezone(zone).date()
        clocks = default_times() if times is None else times
        for offset in range(-1, (last - today).days + 2):
            day = today + timedelta(days=offset)
            for clock in clocks:
                if (slot := local_slot(day, clock, zone)) is not None:
                    updates.append(slot)
    return tuple(updates)


def in_update_window(now: datetime) -> bool:
    return any(slot - QUIET_BEFORE <= now <= slot + QUIET_AFTER for slot in update_times(now))


def update_windows(now: datetime, horizon: timedelta) -> tuple[tuple[datetime, datetime], ...]:
    end = now + horizon
    windows: list[tuple[datetime, datetime]] = []
    for slot in sorted(update_times(now, through=end)):
        first, last = max(now, slot - QUIET_BEFORE), min(end, slot + QUIET_AFTER)
        if first > last:
            continue
        if windows and first <= windows[-1][1]:
            previous, previous_end = windows[-1]
            windows[-1] = (previous, max(previous_end, last))
        else:
            windows.append((first, last))
    return tuple(windows)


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
        or EpiasCollectionJob.objects.filter(
            holding(EpiasJobStatus.RUNNING, now)
            | Q(pk__in=due_epias_jobs(now).values("pk"))
            | Q(pk__in=due_epias_jobs(lookahead).values("pk"))
        ).exists()
        or bool(pending_calibration_ids(now, limit=1))
        or bool(pending_calibration_ids(lookahead, limit=1))
        or CalibrationRun.objects.filter(holding(CalibrationStatus.RUNNING, now)).exists()
    )


def unit_in_flight(now: datetime, *, exclude_unit_id: int | None = None) -> bool:
    units = RetrospectiveUnit.objects.filter(
        holding(UnitStatus.RUNNING, now) | Q(dispatched_at__gt=now - DISPATCH_RESERVATION)
    )
    if exclude_unit_id is not None:
        units = units.exclude(pk=exclude_unit_id)
    return units.exists()


def live_priority(now: datetime) -> bool:
    return in_update_window(now) or live_work_open(now)


def quiet(now: datetime) -> bool:
    return not unit_in_flight(now) and not live_priority(now)
