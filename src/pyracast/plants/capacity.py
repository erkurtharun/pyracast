from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from itertools import pairwise
from math import isfinite
from typing import Literal, Protocol, TypedDict
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.contrib.postgres.expressions import ArraySubquery
from django.db import transaction
from django.db.models import F, Max, OuterRef, QuerySet, Subquery
from django.db.models.functions import JSONObject
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from pyracast.accounts.authorization import authorize_workspace_admin
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.plants.models import (
    CapacityOrigin,
    Plant,
    PlantCapacity,
    PlantCapacityRow,
    PlantEventAction,
    PlantMethodFacts,
)
from pyracast.plants.parameters import declaration
from pyracast.regions.models import Region

POSITIVE_CAPACITY = _("Enter a value above 0.")
EARLIER_DAY = _("Choose today or an earlier day.")
BEFORE_PRODUCTION = _("Choose the production start date or a later day.")
DUPLICATE_DAY = _("There is already a change on this day.")
EQUAL_BEFORE = _("The values are the same as the period before. Change a value.")
EQUAL_AFTER = _("The values are the same as the period after. Change a value.")
DELETE_CURRENT = _("This change cannot be deleted because no current values would remain.")
CAPACITY_FIELDS = ("dc_capacity_mw", "export_limit_mw", "capacities_from")


class Dated(Protocol):
    @property
    def first_day(self) -> date: ...


@dataclass(frozen=True)
class Values:
    export_limit_mw: float
    dc_capacity_mw: float
    first_day: date | None = None


@dataclass(frozen=True)
class Row:
    entry: int
    first_day: date
    export_limit_mw: float
    dc_capacity_mw: float

    @property
    def values(self) -> tuple[float, float]:
        return self.export_limit_mw, self.dc_capacity_mw


@dataclass(frozen=True)
class Add:
    row: Row


@dataclass(frozen=True)
class Correct:
    row: Row


@dataclass(frozen=True)
class Delete:
    entry: int


type Operation = Add | Correct | Delete


class RowDetails(TypedDict):
    first_day: str
    export_limit_mw: float
    dc_capacity_mw: float


class CapacityRowJSON(RowDetails):
    entry: int


class CapacityConflictError(ConflictError):
    def __init__(self, plant: Plant, entry: int) -> None:
        super().__init__(ErrorCode.CAPACITY_ENTRY_CHANGED, details={"entry": entry})
        self.current = plant


def in_force[T: Dated](rows: Sequence[T], day: date) -> T | None:
    return next((row for row in reversed(rows) if row.first_day <= day), None)


def history_start(facts: PlantMethodFacts, capacity: PlantCapacity) -> date:
    return max(facts.history_from, capacity_rows(capacity)[0].first_day)


def first_difference(before: Sequence[Row], after: Sequence[Row]) -> date | None:
    dates = sorted({row.first_day for row in (*before, *after)})
    for day in dates:
        old, new = in_force(before, day), in_force(after, day)
        if (old.values if old else None) != (new.values if new else None):
            return day
    return None


def check_rows(
    rows: Sequence[Row],
    today: date,
    production_start: date,
    changed_entry: int | None = None,
    *,
    day_field: str = "first_day",
) -> None:
    ordered = sorted(rows, key=lambda row: row.first_day)
    if not ordered or ordered[0].first_day > today:
        raise DomainError(ErrorCode.INVALID_REQUEST, EARLIER_DAY, field=day_field)
    if ordered[0].first_day < production_start:
        raise DomainError(ErrorCode.INVALID_REQUEST, BEFORE_PRODUCTION, field=day_field)
    for row in ordered:
        for field in ("export_limit_mw", "dc_capacity_mw"):
            value = getattr(row, field)
            if isinstance(value, bool) or not isfinite(value) or value <= 0:
                raise DomainError(ErrorCode.INVALID_REQUEST, POSITIVE_CAPACITY, field=field)
    for previous, row in pairwise(ordered):
        if previous.first_day == row.first_day:
            entry = row.entry if previous.entry == changed_entry else previous.entry
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                DUPLICATE_DAY,
                field="first_day",
                details={"entry": entry},
            )
        if previous.values == row.values:
            message = EQUAL_AFTER if previous.entry == changed_entry else EQUAL_BEFORE
            raise DomainError(ErrorCode.INVALID_REQUEST, message, field="export_limit_mw")


def apply(
    operation: Operation,
    base: Sequence[Row],
    latest: Sequence[Row],
    *,
    today: date,
    production_start: date,
    plant: Plant,
) -> list[Row] | None:
    if isinstance(operation, Add):
        request = operation.row
        existing = next((row for row in latest if row.first_day == request.first_day), None)
        if (
            existing
            and existing.values == request.values
            and all(row.first_day != request.first_day for row in base)
        ):
            return None
        result = [*latest, request]
        entry = request.entry
    else:
        entry = operation.entry if isinstance(operation, Delete) else operation.row.entry
        original = next((row for row in base if row.entry == entry), None)
        current = next((row for row in latest if row.entry == entry), None)
        if original is None:
            raise DomainError(ErrorCode.INVALID_REQUEST, field="entry")
        if current == (None if isinstance(operation, Delete) else operation.row):
            return None
        if current != original:
            raise CapacityConflictError(plant, entry)
        result = [row for row in latest if row.entry != entry]
        if isinstance(operation, Delete):
            if in_force(result, today) is None:
                raise DomainError(ErrorCode.INVALID_REQUEST, DELETE_CURRENT, field="entry")
            index = list(latest).index(original)
            if 0 < index < len(latest) - 1 and latest[index - 1].values == latest[index + 1].values:
                del result[index]
        else:
            result.append(operation.row)
    check_rows(result, today, production_start, entry)
    return sorted(result, key=lambda row: row.first_day)


def latest_capacity(plant_id: int, *, as_of: datetime | None = None) -> PlantCapacity | None:
    revisions = PlantCapacity.objects.filter(plant_id=plant_id)
    if as_of is not None:
        revisions = revisions.filter(recorded_at__lte=as_of).order_by("-recorded_at", "-revision")
    else:
        revisions = revisions.order_by("-revision")
    return revisions.prefetch_related("rows").first()


def capacity_rows_subquery(capacity_id: OuterRef) -> ArraySubquery:
    rows = (
        PlantCapacityRow.objects.filter(capacity_id=capacity_id)
        .order_by("first_day")
        .values(
            item=JSONObject(
                entry=F("entry"),
                first_day=F("first_day"),
                export_limit_mw=F("export_limit_mw"),
                dc_capacity_mw=F("dc_capacity_mw"),
            )
        )
    )
    return ArraySubquery(rows)


def decode_capacity_rows(rows: Sequence[CapacityRowJSON]) -> tuple[Row, ...]:
    return tuple(
        Row(
            row["entry"],
            date.fromisoformat(row["first_day"]),
            row["export_limit_mw"],
            row["dc_capacity_mw"],
        )
        for row in rows
    )


def with_latest_capacity(plants: QuerySet[Plant]) -> QuerySet[Plant]:
    rows = capacity_rows_subquery(OuterRef("pk"))
    revision = (
        PlantCapacity.objects.filter(plant_id=OuterRef("pk"))
        .order_by("-revision")
        .values(item=JSONObject(revision=F("revision"), rows=rows))[:1]
    )
    return plants.annotate(capacity_version=Subquery(revision))


def plant_capacity(plant: Plant) -> tuple[int, tuple[Row, ...]] | None:
    if (version := getattr(plant, "capacity_version", None)) is not None:
        return version["revision"], decode_capacity_rows(version["rows"])
    if (capacity := latest_capacity(plant.pk)) is None:
        return None
    return capacity.revision, capacity_rows(capacity)


def capacity_rows(capacity: PlantCapacity) -> tuple[Row, ...]:
    return tuple(
        Row(row.entry, row.first_day, row.export_limit_mw, row.dc_capacity_mw)
        for row in capacity.rows.all()
    )


def first_capacity_day(plant_id: int) -> date | None:
    latest = PlantCapacity.objects.filter(plant_id=plant_id).order_by("-revision").values("pk")[:1]
    return (
        PlantCapacityRow.objects.filter(capacity_id=Subquery(latest))
        .order_by("first_day")
        .values_list("first_day", flat=True)
        .first()
    )


def local_day(at: datetime, zone: str) -> date:
    return at.astimezone(ZoneInfo(zone)).date()


def details(row: Row) -> RowDetails:
    return {
        "first_day": row.first_day.isoformat(),
        "export_limit_mw": row.export_limit_mw,
        "dc_capacity_mw": row.dc_capacity_mw,
    }


def row_state(row: Row, current: Row | None, today: date) -> Literal["current", "planned", "past"]:
    if row == current:
        return "current"
    return "planned" if row.first_day > today else "past"


def record_capacity(
    plant: Plant,
    rows: Sequence[Row],
    *,
    actor: User,
    origin: CapacityOrigin,
    revision: int,
    recorded_at: datetime,
) -> PlantCapacity:
    capacity = PlantCapacity.objects.create(
        plant=plant, revision=revision, recorded_at=recorded_at, actor=actor, origin=origin
    )
    PlantCapacityRow.objects.bulk_create(
        PlantCapacityRow(
            capacity=capacity,
            entry=row.entry,
            first_day=row.first_day,
            export_limit_mw=row.export_limit_mw,
            dc_capacity_mw=row.dc_capacity_mw,
        )
        for row in rows
    )
    return capacity


def declare_capacity(
    actor: User,
    plant: Plant,
    region: Region,
    values: Values,
    production_start: date,
    *,
    platform: bool,
) -> None:
    now = timezone.now()
    today = local_day(now, region.timezone)
    rows = [
        Row(1, values.first_day or production_start, values.export_limit_mw, values.dc_capacity_mw)
    ]
    check_rows(rows, today, production_start, day_field="capacities_from")
    record_capacity(
        plant,
        rows,
        actor=actor,
        revision=1,
        recorded_at=now,
        origin=CapacityOrigin.PLATFORM if platform else CapacityOrigin.WORKSPACE,
    )


def save_capacity(
    actor: User,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    revision: int,
    operation: Operation,
    *,
    platform: bool = False,
) -> Plant:
    from pyracast.plants.operations import EDIT_BLOCK_MESSAGES, _locked_plant, plant_edit_block

    with transaction.atomic():
        authorize_workspace_admin(actor, tenant_id, platform=platform)
        region = Region.objects.active().select_for_update().get(pk=region_id, tenant_id=tenant_id)
        plant = _locked_plant(pk=plant_id, region=region)
        plant.region = region
        if block := plant_edit_block(region):
            raise DomainError(ErrorCode.PLANT_EDIT_BLOCKED, EDIT_BLOCK_MESSAGES[block])
        record = declaration(plant)
        if record is None:
            raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
        latest = PlantCapacity.objects.filter(plant=plant).latest("revision")
        before = capacity_rows(latest)
        if platform and (
            not isinstance(operation, Correct)
            or plant.current_configuration_id is not None
            or operation.row.entry != before[0].entry
        ):
            raise DomainError(ErrorCode.INVALID_REQUEST)
        if revision == latest.revision:
            base = before
        else:
            original = PlantCapacity.objects.filter(plant=plant, revision=revision).first()
            if original is None:
                raise DomainError(ErrorCode.INVALID_REQUEST, field="revision")
            base = capacity_rows(original)
        if isinstance(operation, Add):
            highest = PlantCapacityRow.objects.filter(capacity__plant=plant).aggregate(
                last=Max("entry")
            )["last"]
            operation = Add(replace(operation.row, entry=highest + 1))
        now = timezone.now()
        today = local_day(now, region.timezone)
        after = apply(
            operation,
            base,
            before,
            today=today,
            production_start=record.production_start,
            plant=plant,
        )
        if after is not None:
            record_capacity_change(
                actor,
                plant,
                latest.revision + 1,
                operation,
                before,
                after,
                now,
                platform=platform,
            )
        return plant


def record_capacity_change(
    actor: User,
    plant: Plant,
    revision: int,
    operation: Operation,
    before: Sequence[Row],
    after: Sequence[Row],
    now: datetime,
    *,
    platform: bool,
) -> None:
    from pyracast.plants.calibration_runs import SupersedeReason, supersede_open_runs
    from pyracast.plants.events import record_plant_event

    stored = record_capacity(
        plant,
        after,
        actor=actor,
        revision=revision,
        recorded_at=now,
        origin=CapacityOrigin.PLATFORM if platform else CapacityOrigin.WORKSPACE,
    )
    record_plant_event(
        PlantEventAction.CAPACITY_CHANGED,
        plant_id=plant.pk,
        actor=actor,
        details={
            "revision": stored.revision,
            "operation": type(operation).__name__.lower(),
            "before": [details(row) for row in before],
            "after": [details(row) for row in after],
        },
    )
    supersede_open_runs([plant.pk], SupersedeReason.CAPACITY_CHANGED, now)
    if (changed := first_difference(before, after)) is not None and changed <= local_day(
        now, plant.region.timezone
    ):
        from pyracast.method_forecasts.outage_runtime import recheck_capacity_history

        recheck_capacity_history(plant, changed, now)
