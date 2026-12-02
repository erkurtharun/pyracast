from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, TypedDict
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.core.paginator import Page, Paginator
from django.db import IntegrityError, transaction
<<<<<<< HEAD
from django.db.models import Case, Count, Q, QuerySet, When
=======
from django.db.models import Count, F, Q, QuerySet
>>>>>>> a517d258 (Issue today's forecast at each plant update)

from pyracast.accounts.authorization import require_platform_admin
from pyracast.db import violated_constraint
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.forecasts.models import CollectionSchedule
from pyracast.forecasts.scheduler import Collecting, collection_gate
from pyracast.hosted_weather.plan import SINGLE_RUNS_FROM
from pyracast.local_time import local_slot
from pyracast.plants.models import (
    ForecastSeries,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    MountingType,
    Plant,
    PlantMethodFacts,
)

from .gate import DAY
from .models import (
    MethodSlotJob,
    RequestStatus,
    RetrospectiveRequest,
    RetrospectiveUnit,
    UnitOutcome,
    UnitStatus,
)
from .runtime import lock_plant

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations

MAX_UNITS = 1000
RESULT_PAGE = 20
OPEN_REQUEST_CONSTRAINT = "retrospectiverequest_open_plant_uniq"


@dataclass(frozen=True)
class Period:
    first: date
    last: date
    times: tuple[str, ...]


@dataclass(frozen=True)
class Slot:
    target_date: date
    slot_at: datetime


def latest_facts(plant: Plant) -> PlantMethodFacts | None:
    return PlantMethodFacts.objects.filter(plant=plant).order_by("-revision").first()


def _slots_on(day: date, times: tuple[str, ...], zone: ZoneInfo) -> Iterator[Slot]:
    for clock in times:
        slot = local_slot(day - DAY, clock, zone)
        if slot is not None:
            yield Slot(day, slot)


def _period(plant: Plant, now: datetime, facts: PlantMethodFacts) -> Period | None:
    configuration = plant.current_configuration
    if configuration is None or configuration.mounting_type != MountingType.TRACKING:
        return None
    region = plant.region
    gate = collection_gate(region, CollectionSchedule.objects.filter(region=region).first())
    if not isinstance(gate, Collecting) or not gate.timing.times:
        return None

    zone = ZoneInfo(region.timezone)
    first = max(SINGLE_RUNS_FROM.date() + 2 * DAY, facts.history_from + 60 * DAY)
    first_job = (
        MethodSlotJob.objects.filter(plant=plant)
        .order_by("slot_at")
        .values_list("slot_at", flat=True)
        .first()
    )
    boundary = facts.recorded_at if first_job is None else first_job
    first_issue = (
        MethodIssue.objects.filter(
            plant=plant,
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
            issued_at__lt=F("cutoff_at"),
        )
        .order_by("target_date")
        .values_list("target_date", flat=True)
        .first()
    )
    last = min(now.astimezone(zone).date() - DAY, boundary.astimezone(zone).date() + DAY)
    if first_issue is not None:
        last = min(last, first_issue - DAY)
    times = gate.timing.times
    while last >= first:
        if all(slot.slot_at < boundary for slot in _slots_on(last, times, zone)):
            return Period(first, last, times)
        last -= DAY
    return None


def computable_period(plant: Plant, now: datetime) -> Period | None:
    if not Plant.objects.active().filter(pk=plant.pk).exists():
        return None
    facts = latest_facts(plant)
    return _period(plant, now, facts) if facts is not None else None


def requested_slots(
    plant: Plant,
    first: date,
    last: date,
    times: tuple[str, ...] | None,
    now: datetime,
) -> tuple[Slot, ...]:
    return _requested_slots(plant, computable_period(plant, now), first, last, times)


def _requested_slots(
    plant: Plant,
    period: Period | None,
    first: date,
    last: date,
    times: tuple[str, ...] | None,
) -> tuple[Slot, ...]:
    if period is None or first < period.first:
        raise DomainError(ErrorCode.DATE_OUT_OF_RANGE, field="first_day")
    if first > last or last > period.last:
        raise DomainError(ErrorCode.DATE_OUT_OF_RANGE, field="last_day")
    selected = period.times if times is None else times
    if (
        not selected
        or len(set(selected)) != len(selected)
        or not set(selected) <= set(period.times)
    ):
        raise DomainError(ErrorCode.INVALID_REQUEST, field="times")
    days = (last - first).days + 1
    if days * len(selected) > MAX_UNITS:
        raise DomainError(ErrorCode.INVALID_REQUEST, field="last_day")
    zone = ZoneInfo(plant.region.timezone)
    ordered = tuple(sorted(selected))
    return tuple(
        slot for offset in range(days) for slot in _slots_on(first + offset * DAY, ordered, zone)
    )


def issue_keys(plant: Plant) -> QuerySet[MethodIssue]:
    return MethodIssue.objects.filter(plant=plant, version=ForecastSeries.OPEN_BLEND_V2)


def _new_unit(request: RetrospectiveRequest, slot: Slot, held: set[Slot]) -> RetrospectiveUnit:
    unit = RetrospectiveUnit(
        request=request,
        target_date=slot.target_date,
        slot_at=slot.slot_at,
        available_at=request.created_at,
    )
    if slot in held:
        unit.status = UnitStatus.DONE
        unit.outcome = UnitOutcome.ALREADY_THERE
        unit.finished_at = request.created_at
    return unit


def _open_request_conflict() -> ConflictError:
    return ConflictError(
        ErrorCode.PENDING_REQUEST_LIMIT, "A retrospective request is already open for this plant."
    )


def start_retrospective(
    actor: User,
    region_id: int,
    first: date,
    last: date,
    times: tuple[str, ...],
    *,
    expected_facts: int,
    now: datetime,
) -> RetrospectiveRequest:
    require_platform_admin(actor)
    identity = (
        Plant.objects.active()
        .filter(region_id=region_id)
        .values_list("region__tenant_id", "pk")
        .first()
    )
    if identity is None:
        raise DomainError(ErrorCode.NOT_FOUND, status=404)
    tenant_id, plant_id = identity
    try:
        with transaction.atomic():
            plant = lock_plant(tenant_id, region_id, plant_id, nowait=True)
            if plant is None:
                raise DomainError(ErrorCode.NOT_FOUND, status=404)
            facts = latest_facts(plant)
            if facts is None:
                raise DomainError(ErrorCode.DATE_OUT_OF_RANGE, field="first_day")
            if facts.pk != expected_facts:
                raise ConflictError(ErrorCode.CONFLICT, details={"expected_facts": facts.pk})
            slots = _requested_slots(plant, _period(plant, now, facts), first, last, times)
            if not slots:
                raise DomainError(ErrorCode.INVALID_REQUEST, field="times")
            held = {
                Slot(day, update)
                for day, update in issue_keys(plant)
                .filter(target_date__range=(first, last))
                .values_list("target_date", "slot_at")
            }
            finished = all(slot in held for slot in slots)
            if (
                finished
                and RetrospectiveRequest.objects.filter(
                    plant=plant, status=RequestStatus.OPEN
                ).exists()
            ):
                raise _open_request_conflict()
            request = RetrospectiveRequest.objects.create(
                plant=plant,
                facts=facts,
                actor=actor,
                first_day=first,
                last_day=last,
                times=sorted(times),
                created_at=now,
                status=RequestStatus.FINISHED if finished else RequestStatus.OPEN,
                finished_at=now if finished else None,
            )
            RetrospectiveUnit.objects.bulk_create(
                [_new_unit(request, slot, held) for slot in slots]
            )
            return request
    except IntegrityError as error:
        if violated_constraint(error) == OPEN_REQUEST_CONSTRAINT:
            raise _open_request_conflict() from error
        raise


@dataclass(frozen=True)
class RequestProgress:
    id: int
    facts_id: int
    actor_name: str
    first_day: date
    last_day: date
    times: tuple[str, ...]
    created_at: datetime
    status: str
    finished_at: datetime | None
    total: int
    computed: int
    already_there: int
    not_computed_count: int

    @property
    def completed(self) -> int:
        return self.computed + self.already_there + self.not_computed_count


@dataclass(frozen=True)
class DayResult:
    target_date: date
    time: str
    state: str
    reason: str


@dataclass(frozen=True)
class RequestPage:
    progress: RequestProgress
    results: tuple[DayResult, ...]
    pagination: Page[int]


@dataclass(frozen=True)
class RetrospectivePage:
    period: Period | None
    expected_facts: int | None
    default_times: tuple[str, ...]
    settled: bool
    current: RequestProgress | None
    recent: tuple[RequestProgress, ...]
    not_held: Mapping[str, int]


def _remaining_times(
    plant: Plant, period: Period, facts: PlantMethodFacts
) -> tuple[tuple[str, ...], dict[str, int]]:
    dates = (period.first, period.last)
    held = set(
        issue_keys(plant)
        .filter(origin=MethodIssueOrigin.RETROSPECTIVE, target_date__range=dates)
        .values_list("target_date", "slot_at")
    )
    refused = set(
        RetrospectiveUnit.objects.filter(
            request__facts=facts,
            outcome=UnitOutcome.NOT_COMPUTED,
            target_date__range=dates,
        )
        .exclude(reason=MethodIssueStatus.ATTEMPTS_EXHAUSTED)
        .values_list("target_date", "slot_at")
    )
    zone = ZoneInfo(plant.region.timezone)
    days = (period.last - period.first).days + 1
    not_held: dict[str, int] = {}
    defaults: tuple[str, ...] = ()
    for clock in sorted(period.times, reverse=True):
        remaining = {
            (slot.target_date, slot.slot_at)
            for offset in range(days)
            for slot in _slots_on(period.first + offset * DAY, (clock,), zone)
        } - held
        not_held[clock] = len(remaining)
        if not defaults and remaining - refused:
            defaults = (clock,)
    return defaults, not_held


class ProgressCounts(TypedDict):
    total: int
    computed: int
    already_there: int
    not_computed_count: int


def _requests(region_id: int) -> QuerySet[RetrospectiveRequest]:
    return RetrospectiveRequest.objects.filter(
        plant__in=Plant.objects.active().filter(region_id=region_id)
    ).order_by("-created_at", "-pk")


def _with_counts(
    requests: QuerySet[RetrospectiveRequest],
) -> QuerySet[WithAnnotations[RetrospectiveRequest, ProgressCounts]]:
    return requests.select_related("actor", "plant__region").annotate(
        total=Count("units"),
        computed=Count("units", filter=Q(units__outcome=UnitOutcome.COMPUTED)),
        already_there=Count("units", filter=Q(units__outcome=UnitOutcome.ALREADY_THERE)),
        not_computed_count=Count("units", filter=Q(units__outcome=UnitOutcome.NOT_COMPUTED)),
    )


def _progress(request: WithAnnotations[RetrospectiveRequest, ProgressCounts]) -> RequestProgress:
    return RequestProgress(
        request.pk,
        request.facts_id,
        request.actor.username,
        request.first_day,
        request.last_day,
        tuple(request.times),
        request.created_at,
        request.status,
        request.finished_at,
        request.total,
        request.computed,
        request.already_there,
        request.not_computed_count,
    )


def has_requests(plant: Plant) -> bool:
    return RetrospectiveRequest.objects.filter(plant=plant).exists()


def retrospective_page(region_id: int, now: datetime) -> RetrospectivePage | None:
    plants = Plant.objects.active().filter(region_id=region_id)
    plant = plants.select_related("region").first()
    if plant is None:
        return None
    facts = latest_facts(plant)
    period = None
    defaults: tuple[str, ...] = ()
    not_held: dict[str, int] = {}
    if facts is not None:
        period = _period(plant, now, facts)
        if period is not None:
            defaults, not_held = _remaining_times(plant, period, facts)
    requests = _requests(region_id)
    recent = list(_with_counts(requests.filter(pk__in=requests.values("pk")[:10])))
    current = _with_counts(requests.filter(status=RequestStatus.OPEN)).first()
    if current is None and recent:
        current = recent[0]
    return RetrospectivePage(
        period,
        facts.pk if facts is not None else None,
        defaults,
        period is not None and not defaults,
        _progress(current) if current is not None else None,
        tuple(_progress(request) for request in recent),
        not_held,
    )


def request_progress(
    region_id: int, request_id: int | None, *, page: int, failed_only: bool
) -> RequestPage | None:
    requests = _requests(region_id)
    if request_id is None:
        preferred = requests.order_by(
            Case(When(status=RequestStatus.OPEN, then=0), default=1), "-created_at", "-pk"
        )
        requests = requests.filter(pk__in=preferred.values("pk")[:1])
    else:
        requests = requests.filter(pk=request_id)
    request = _with_counts(requests).first()
    if request is None:
        return None
    progress = _progress(request)
    zone = ZoneInfo(request.plant.region.timezone)
    units = request.units.order_by("-target_date", "-slot_at", "pk")
    count = progress.total
    if failed_only:
        units = units.filter(outcome=UnitOutcome.NOT_COMPUTED)
        count = progress.not_computed_count
    pagination = Paginator(range(count), RESULT_PAGE).get_page(page)
    offset = (pagination.number - 1) * RESULT_PAGE
    rows = units.values_list("target_date", "slot_at", "status", "outcome", "reason")
    results = tuple(
        DayResult(day, slot.astimezone(zone).strftime("%H:%M"), outcome or status, reason)
        for day, slot, status, outcome, reason in rows[offset : offset + RESULT_PAGE]
    )
    return RequestPage(progress, results, pagination)
