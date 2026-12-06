from datetime import datetime

from django.db.models import Q

from pyracast.background.deadlines import ACTORS, DISPATCH_RESERVATION
from pyracast.background.lease import holding
from pyracast.forecasts.jobs.ready import ready_jobs
from pyracast.forecasts.models import CollectionEndpoint, CollectionJob, CollectionJobStatus
from pyracast.metering.market_priority import due_epias_jobs
from pyracast.metering.models import EpiasCollectionJob, EpiasJobStatus
from pyracast.plants.models import CalibrationRun, CalibrationStatus
from pyracast.plants.training import pending_calibration_ids
from pyracast.update_clock import in_update_window

from .models import RetrospectiveUnit, UnitStatus
from .slots import method_slot_open

LIVE_WORK_LOOKAHEAD = ACTORS["compute_retrospective_unit"].longest_run


def live_work_open(now: datetime) -> bool:
    lookahead = now + LIVE_WORK_LOOKAHEAD
    return (
        method_slot_open(now, lookahead)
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
