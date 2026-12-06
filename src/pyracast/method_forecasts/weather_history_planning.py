from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time
from functools import cached_property
from typing import cast

from pyracast.hosted_weather.models import HostedRunAbsence, WeatherHistoryLoad
from pyracast.hosted_weather.plan import (
    NAMED_RUN_LOOKBACK,
    HistoryItem,
    history_horizon,
    history_plan,
    is_history_purchase,
    run_published_at,
)
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.hosted_weather.selection import (
    SetAsideEntry,
    history_item_key,
    marker_time,
    pending_items,
)
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import Point
from pyracast.plants.models import Plant, PlantConfiguration, PlantSubmission

from .weather_history_eligibility import (
    DAY,
    HistorySite,
    MeterEvidence,
    history_site,
    manual_days,
    meter_evidence,
)

RECENT_DAYS = 30 * DAY
type ItemKey = tuple[str, str, datetime]
type ManualDays = Callable[[Plant, HistorySite, MeterEvidence, datetime], frozenset[date]]


@dataclass(frozen=True)
class WeatherScope:
    site: HistorySite
    days: frozenset[date]

    @cached_property
    def last_day(self) -> date:
        return max(self.days)

    @property
    def first_day(self) -> date | None:
        return min(self.days, default=None)


@dataclass(frozen=True, slots=True)
class WeatherHistoryQuote:
    first_day: date | None = None
    keys: tuple[HistoryItem, ...] = ()
    total: int = 0
    ready: int = 0
    unavailable: int = 0
    waiting: bool = False
    deferred_until: datetime | None = None

    @property
    def planned(self) -> int:
        return len(self.keys)


@dataclass(frozen=True, slots=True)
class _Markers:
    deferred: dict[str, datetime]
    recovery: set[str]
    refused: set[str]


def _item_key(item: HistoryItem) -> ItemKey:
    return (item.model, item.kind, item.window.start)


def _scope_markers(
    plant_id: int,
    point: Point,
    mode: Mode,
    now: datetime,
    scope: WeatherScope,
    load: WeatherHistoryLoad | None,
) -> _Markers:
    previous = (
        WeatherHistoryLoad.objects.filter(
            plant_id=plant_id,
            latitude=coordinate_decimal(point.latitude),
            longitude=coordinate_decimal(point.longitude),
            mode=mode,
        )
        .exclude(set_aside={})
        .values_list("pk", "set_aside")
    )
    deferred: dict[str, datetime] = {}
    recovery: set[str] = set()
    refused: set[str] = set()
    for identifier, markers in previous:
        same_load = load is not None and load.pk == identifier
        for key, entry in cast(dict[str, SetAsideEntry], markers).items():
            if (until := marker_time(entry.get("deferred_until"))) is not None and until > now:
                deferred[key] = max(deferred.get(key, until), until)
            if (attempt := marker_time(entry.get("recovered_at"))) is not None and (
                same_load or attempt.astimezone(scope.site.zone).date() == scope.site.today
            ):
                recovery.add(key)
            if same_load and entry.get("refused"):
                refused.add(key)
    return _Markers(deferred, recovery, refused)


def _absences(plan: tuple[HistoryItem, ...], point: Point, mode: Mode) -> set[ItemKey]:
    named = [item.window.start for item in plan if item.run_time is not None]
    if not named:
        return set()
    return set(
        HostedRunAbsence.objects.filter(
            latitude=coordinate_decimal(point.latitude),
            longitude=coordinate_decimal(point.longitude),
            mode=mode,
            first_hour__range=(min(named), max(named)),
        ).values_list("model", "kind", "first_hour")
    )


def _utc_day(day: date, scope: WeatherScope) -> date:
    return datetime.combine(day, time.min, scope.site.zone).astimezone(UTC).date()


def _covered(scope: WeatherScope, item: HistoryItem, *, through_latest: bool) -> bool:
    day = item.window.start.date()
    if item.run_time is None:
        local_day = item.window.start.astimezone(scope.site.zone).date()
        next_local_day = item.window.end.astimezone(scope.site.zone).date()
        return (
            local_day in scope.days
            or (_utc_day(next_local_day, scope) == day and next_local_day in scope.days)
            or (through_latest and day >= _utc_day(scope.last_day, scope))
        )
    return any(
        day + offset * DAY in scope.days for offset in range(NAMED_RUN_LOOKBACK.days + 1)
    ) or (through_latest and day >= scope.last_day)


def _eligible_items(
    scope: WeatherScope, first: date, until: datetime, as_of: datetime, *, through_latest: bool
) -> tuple[HistoryItem, ...]:
    return tuple(
        item
        for item in history_plan(first, scope.site.zone, until)
        if item.window.start <= until
        and _covered(scope, item, through_latest=through_latest)
        and (item.run_time is None or run_published_at(item.model, item.run_time) <= as_of)
    )


def _quote(
    scope: WeatherScope,
    plant_id: int,
    plan: tuple[HistoryItem, ...],
    now: datetime,
    *,
    before: datetime,
    mode: Mode,
    load: WeatherHistoryLoad | None = None,
) -> WeatherHistoryQuote:
    point = scope.site.point
    pending = pending_items(plan, point, mode, before)
    absent = _absences(plan, point, mode)
    markers = _scope_markers(plant_id, point, mode, now, scope, load)
    keys = []
    unavailable = 0
    deferred: list[datetime] = []
    for key, version in pending:
        identity = history_item_key(key)
        if _item_key(key) in absent:
            unavailable += 1
        elif deadline := markers.deferred.get(identity):
            deferred.append(deadline)
        elif identity not in markers.refused and (version == 1 or identity not in markers.recovery):
            keys.append(key)
    return WeatherHistoryQuote(
        scope.first_day,
        tuple(keys),
        len(plan),
        len(plan) - len(pending),
        unavailable,
        deferred_until=min(deferred, default=None),
    )


def quote_scope(scope: WeatherScope, plant_id: int, now: datetime) -> WeatherHistoryQuote:
    first = scope.first_day
    if first is None:
        return WeatherHistoryQuote()
    until = history_horizon(now)
    plan = _eligible_items(
        scope, first, until, now, through_latest=_has_current_coverage(scope, until)
    )
    return _quote(scope, plant_id, plan, now, before=now, mode=Mode.PAID)


def quote_weather_history(
    plant: Plant, now: datetime, *, approval: PlantSubmission | PlantConfiguration | None = None
) -> WeatherHistoryQuote:
    site = history_site(plant, now, approval=approval)
    if site is None:
        return WeatherHistoryQuote()
    evidence = meter_evidence(plant, site, now)
    days = manual_days(plant, site, evidence, now) | evidence.expected
    if not days:
        return WeatherHistoryQuote(waiting=evidence.connection_revision is not None)
    return quote_scope(WeatherScope(site, days), plant.pk, now)


def delivery_scope(
    load: WeatherHistoryLoad,
    plant: Plant,
    now: datetime,
    *,
    read_manual_days: ManualDays = manual_days,
) -> WeatherScope | None:
    site = history_site(plant, now, through=load.until)
    if site is None or (
        site.revision,
        coordinate_decimal(site.point.latitude),
        coordinate_decimal(site.point.longitude),
    ) != (load.region_revision, load.latitude, load.longitude):
        return None
    pinned_local_day = load.until.astimezone(site.zone).date()
    scoped_site = replace(site, first=max(load.first_day, site.first), today=pinned_local_day)
    evidence = meter_evidence(plant, scoped_site, now)
    pinned = frozenset(load.production_days)
    if pinned and pinned <= evidence.expected:
        return WeatherScope(site, pinned)
    days = read_manual_days(plant, scoped_site, evidence, now) | evidence.expected
    if not days and evidence.connection_revision is None:
        return None
    return WeatherScope(site, days & pinned if pinned else days)


def _has_current_coverage(scope: WeatherScope, until: datetime) -> bool:
    local_horizon = until.astimezone(scope.site.zone).date()
    return scope.last_day >= local_horizon - NAMED_RUN_LOOKBACK


def _extends_to_horizon(scope: WeatherScope, load: WeatherHistoryLoad) -> bool:
    return _has_current_coverage(scope, load.until) and (
        not load.production_days or max(load.production_days) in scope.days
    )


def item_in_scope(scope: WeatherScope, load: WeatherHistoryLoad, item: HistoryItem) -> bool:
    return bool(
        scope.days
        and is_history_purchase(item, load.first_day, scope.site.zone, load.until)
        and (
            item.run_time is None or run_published_at(item.model, item.run_time) <= load.created_at
        )
        and _covered(scope, item, through_latest=_extends_to_horizon(scope, load))
    )


def item_version(load: WeatherHistoryLoad, item: HistoryItem, now: datetime) -> int | None:
    point = Point(float(load.latitude), float(load.longitude))
    mode = Mode(load.mode)
    pending = pending_items((item,), point, mode, load.created_at)
    if not pending or _absences((item,), point, mode):
        return None
    marker = cast(dict[str, SetAsideEntry], load.set_aside).get(history_item_key(item), {})
    _, version = pending[0]
    if marker.get("refused") or (version > 1 and marker.get("recovered_at")):
        return None
    until = marker_time(marker.get("deferred_until"))
    return version if until is None or until <= now else None


def _remaining(
    scope: WeatherScope, load: WeatherHistoryLoad, now: datetime, first: date
) -> tuple[HistoryItem, ...]:
    plan = _eligible_items(
        scope, first, load.until, load.created_at, through_latest=_extends_to_horizon(scope, load)
    )
    return _quote(
        scope, load.plant_id, plan, now, before=load.created_at, mode=Mode(load.mode), load=load
    ).keys


def _recent_start(scope: WeatherScope, load: WeatherHistoryLoad) -> date:
    return max(load.first_day, load.until.astimezone(scope.site.zone).date() - RECENT_DAYS)


def has_recent_weather(load: WeatherHistoryLoad, plant: Plant, now: datetime) -> bool:
    scope = delivery_scope(load, plant, now)
    return bool(scope and scope.days and _remaining(scope, load, now, _recent_start(scope, load)))


def delivery_items(
    load: WeatherHistoryLoad, plant: Plant, now: datetime
) -> tuple[HistoryItem, ...]:
    scope = delivery_scope(load, plant, now)
    if scope is None or not scope.days:
        return ()
    recent = set(
        _eligible_items(
            scope,
            _recent_start(scope, load),
            load.until,
            load.created_at,
            through_latest=_extends_to_horizon(scope, load),
        )
    )
    remaining = _remaining(scope, load, now, load.first_day)
    newest = sorted(remaining, key=lambda item: item.window.start, reverse=True)
    return (
        *[item for item in newest if item in recent],
        *[item for item in newest if item not in recent],
    )
