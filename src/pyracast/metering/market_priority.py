from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db.models import Case, F, Func, JSONField, Q, QuerySet, When
from django.db.models.functions import TruncDate

from pyracast.background.deadlines import ACTORS, DISPATCH_RESERVATION
from pyracast.background.lease import claimable
from pyracast.epias import TIMEZONE
from pyracast.metering.lookup_queue import lookup_candidate
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasJobStatus,
    EpiasSourceKind,
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.metering.scheduler import settlement_candidate
from pyracast.plants.models import active_plant
from pyracast.plants.morning_work import method_work_due
from pyracast.regions.models import approved_at_current_revision
from pyracast.update_clock import update_windows

METER = "collect_epias"
PLAN = "collect_first_kgup"
DISCOVERY = "discover_first_kgup"
LOOKUP = "look_up_eic"
SETTLEMENT = "refresh_settlement_directory"
CONSOLE = "manual_plan"


@dataclass(frozen=True, slots=True)
class Candidate:
    kind: str
    work_id: int
    priority: int
    due_at: datetime

    def order(self) -> tuple[int, datetime, bool, int, str]:
        return self.priority, self.due_at, self.kind != PLAN, self.work_id, self.kind


def history_allowed(now: datetime) -> bool:
    duration = ACTORS[METER].longest_run
    return not update_windows(now, duration) and not method_work_due(now, now + duration)


def _daily_meter() -> Q:
    return Q(
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=TruncDate("scheduled_for", tzinfo=TIMEZONE) - timedelta(days=1),
        retry_until__isnull=False,
    )


def meter_priority(job: EpiasCollectionJob) -> int:
    if job.retry_until is None:
        return 5
    if (
        job.source_kind == EpiasSourceKind.REALTIME_GENERATION
        and job.target_date == job.scheduled_for.astimezone(TIMEZONE).date() - timedelta(days=1)
    ):
        return 0
    return 1


def _first_meter(jobs: QuerySet[EpiasCollectionJob], priority: int, field: str) -> Candidate | None:
    row = jobs.order_by(field, "available_at", "pk").values_list("pk", field).first()
    return Candidate(METER, row[0], priority, row[1]) if row else None


def due(now: datetime) -> Q:
    return (
        (Q(status=EpiasJobStatus.PENDING) | claimable(EpiasJobStatus.RUNNING, now))
        & (Q(dispatched_at__isnull=True) | Q(dispatched_at__lte=now - DISPATCH_RESERVATION))
        & Q(available_at__lte=now)
    )


def days_begun(now: datetime) -> Q:
    # A plan is requested only from its own delivery day.
    return Q(target_date__lte=now.astimezone(TIMEZONE).date())


def open_meter_jobs(now: datetime) -> QuerySet[EpiasCollectionJob]:
    return EpiasCollectionJob.objects.filter(
        Q(status=EpiasJobStatus.PENDING) | claimable(EpiasJobStatus.RUNNING, now)
    )


def due_epias_jobs(now: datetime) -> QuerySet[EpiasCollectionJob]:
    return open_meter_jobs(now).filter(
        Q(retry_until__isnull=True) | Q(retry_until__gt=now), available_at__lte=now
    )


def leading(now: datetime) -> Candidate | None:
    plans = OfficialScheduleJob.objects.filter(due(now), days_begun(now))
    meters = due_epias_jobs(now).filter(
        active_plant("plant__"),
        approved_at_current_revision("plant__region__"),
        provider_plant__eic=Func(
            F("connection__eic"), function="to_jsonb", output_field=JSONField()
        ),
        provider_plant__id=Func(
            Case(
                When(
                    source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
                    then=F("connection__settlement_plant_id"),
                ),
                default=F("connection__provider_plant_id"),
            ),
            function="to_jsonb",
            output_field=JSONField(),
        ),
        connection__enabled=True,
        connection_revision=F("connection__revision"),
        configuration_id=F("plant__current_configuration_id"),
        configuration__region_id=F("plant__region_id"),
        configuration__region_revision=F("plant__region__approved_revision"),
    )
    plan = (
        plans.filter(retry_until__gt=now)
        .alias(
            closing_at=Case(When(retry_until__lte=now + timedelta(minutes=30), then="retry_until"))
        )
        .order_by(F("closing_at").asc(nulls_last=True), "-retry_until", "available_at", "pk")
        .values_list("pk", "retry_until")
        .first()
    )
    urgent = [
        candidate
        for candidate in (
            Candidate(PLAN, plan[0], 0, plan[1]) if plan and plan[1] else None,
            _first_meter(meters.filter(_daily_meter()), 0, "retry_until"),
        )
        if candidate
    ]
    if urgent:
        return min(urgent, key=Candidate.order)
    if nightly := _first_meter(meters.filter(retry_until__isnull=False), 1, "available_at"):
        return nightly
    discovery = (
        ScheduleDiscoveryJob.objects.filter(due(now))
        .order_by("available_at", "pk")
        .values_list("pk", "available_at")
        .first()
    )
    if discovery:
        return Candidate(DISCOVERY, discovery[0], 2, discovery[1])
    allowed = history_allowed(now)
    if allowed:
        directories = [
            Candidate(kind, item[1], 3, item[0])
            for kind, item in (
                (LOOKUP, lookup_candidate(now)),
                (SETTLEMENT, settlement_candidate(now)),
            )
            if item is not None
        ]
        if directories:
            return min(directories, key=Candidate.order)
    history = plans.order_by("available_at", "pk").values_list("pk", "available_at").first()
    if history:
        return Candidate(PLAN, history[0], 4, history[1])
    return _first_meter(meters, 5, "available_at") if allowed else None
