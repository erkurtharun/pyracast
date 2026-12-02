from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from math import isfinite
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.utils import timezone

from pyracast.accounts.authorization import tenant_membership
from pyracast.db import read_snapshot
from pyracast.errors import DomainError, ErrorCode
from pyracast.forecasts.faults import DamagedStoredDataError, log_fault, stored_data
from pyracast.forecasts.selection import ForecastSelection, SelectionRule
from pyracast.plants.history import automatic_outlook
from pyracast.plants.issue_choice import Chosen, chosen_days
from pyracast.plants.method_outlook import Issue
from pyracast.plants.models import Plant
from pyracast.plants.production import (
    NativeProduction,
    NativeSlot,
    native_production_days,
    production_timezone,
)
from pyracast.regions.models import Region

FORECAST_DAYS_BEFORE = 7
FORECAST_DAYS_AFTER = 14
PRODUCTION_DAYS_BEFORE = 30
RESOLUTION_MINUTES = 60


@dataclass(frozen=True)
class ForecastRow:
    start: datetime
    end: datetime
    mwh: float | None
    affected_mwh: float | None
    sources: tuple[str, ...] | None


@dataclass(frozen=True)
class Affected:
    status: Literal["estimated", "unknown_impact"]
    total_mwh: float | None
    partial: bool


@dataclass(frozen=True)
class DaylightWindow:
    starts_at: datetime
    ends_at: datetime


@dataclass(frozen=True)
class ForecastDay:
    date: date
    timezone: str
    daylight_windows: tuple[DaylightWindow, ...] | None
    source_kind: str
    freshness: str
    stale_reason: str | None
    unavailable_reason: str | None
    collected_at: datetime | None
    total_mwh: float | None
    partial: bool
    affected: Affected | None
    rows: tuple[ForecastRow, ...]
    issue: Issue | None = None
    rule: SelectionRule | None = None


@dataclass(frozen=True)
class ProductionRow:
    start: datetime
    end: datetime
    mwh: float | None
    quality: str | None
    source: str | None
    provisional: bool | None


@dataclass(frozen=True)
class ProductionDay:
    date: date
    timezone: str
    daylight_windows: tuple[DaylightWindow, ...] | None
    total_mwh: float | None
    complete: bool
    rows: tuple[ProductionRow, ...]


@dataclass(frozen=True)
class PlantDays:
    plant_id: int
    name: str
    today: date
    timezone: str
    forecast: tuple[ForecastDay, ...]
    production: tuple[ProductionDay, ...]


def plant_days(actor: User, tenant_id: int, region_id: int, plant_id: int) -> PlantDays:
    with read_snapshot():
        tenant_membership(actor, tenant_id)
        region = Region.objects.active().get(pk=region_id, tenant_id=tenant_id)
        plant = Plant.objects.get(pk=plant_id, region=region)
        plant.region = region
        now = timezone.now()
        today = now.astimezone(ZoneInfo(region.timezone)).date()
        first = today - timedelta(days=FORECAST_DAYS_BEFORE)
        last = today + timedelta(days=FORECAST_DAYS_AFTER)
        production = _production_days(plant, today, now)
        totals = {day.date: day.total_mwh for day in production}
        selections = chosen_days(plant, first, last, now=now, production=totals.get)
        return PlantDays(
            plant_id=plant.pk,
            name=plant.name,
            today=today,
            timezone=region.timezone,
            forecast=tuple(
                _forecast_day(plant, first + timedelta(days=offset), now, selections)
                for offset in range((last - first).days + 1)
            ),
            production=production,
        )


def _forecast_day(
    plant: Plant, day: date, now: datetime, selections: dict[date, Chosen]
) -> ForecastDay:
    try:
        with stored_data("plant", plant.pk, day, "days"):
            outlook = cast(
                dict[str, Any],
                automatic_outlook(
                    plant, day, RESOLUTION_MINUTES, now, method_selections=selections
                ),
            )
    except DomainError as refusal:
        if refusal.code != ErrorCode.CALCULATION_OUT_OF_RANGE:
            raise
        return _refused_day(plant, day)
    return _projected(day, outlook)


def _projected(day: date, outlook: dict[str, Any]) -> ForecastDay:
    result: dict[str, Any] | None = outlook["result"]
    scenario: dict[str, Any] | None = outlook["outage_scenario"]
    issue: Issue | None = outlook.get("issue")
    selection: ForecastSelection | None = outlook.get("selection") if issue is not None else None
    total, partial = _energy(result)
    return ForecastDay(
        date=day,
        timezone=outlook["timezone"],
        daylight_windows=_forecast_windows(result),
        source_kind=outlook["source_kind"],
        freshness=outlook["freshness"],
        stale_reason=outlook["stale_reason"],
        unavailable_reason=outlook["unavailable_reason"],
        collected_at=issue.issued_at if issue is not None else _collected_at(result),
        total_mwh=total,
        partial=partial,
        affected=_affected(scenario),
        rows=_forecast_rows(result, scenario, mixed=outlook["source_kind"] == "mixed"),
        issue=issue,
        rule=selection.rule if selection is not None else None,
    )


def _refused_day(plant: Plant, day: date) -> ForecastDay:
    return ForecastDay(
        date=day,
        timezone=plant.region.timezone,
        daylight_windows=None,
        source_kind="forecast",
        freshness="missing",
        stale_reason=None,
        unavailable_reason=ErrorCode.CALCULATION_OUT_OF_RANGE,
        collected_at=None,
        total_mwh=None,
        partial=False,
        affected=None,
        rows=(),
    )


def _forecast_windows(result: dict[str, Any] | None) -> tuple[DaylightWindow, ...] | None:
    windows = ((result or {}).get("daylight") or {}).get("windows")
    if not isinstance(windows, list):
        return None

    def boundary(stamp: str) -> datetime:
        value = datetime.fromisoformat(stamp)
        if value.tzinfo is None:
            raise ValueError("A daylight window needs a UTC offset.")
        return value.astimezone(UTC)

    try:
        return tuple(
            DaylightWindow(boundary(row["start"]), boundary(row["end"])) for row in windows
        )
    except KeyError, TypeError, ValueError, OverflowError:
        return None


def _energy(result: dict[str, Any] | None) -> tuple[float | None, bool]:
    if result is None:
        return None, False
    daylight: dict[str, Any] | None = result.get("daylight")
    summary = daylight if daylight is not None else result
    no_daylight = daylight is not None and daylight.get("status") == "polar_night"
    partial = summary.get("complete") is not True and not no_daylight
    if partial and summary.get("coverage_fraction") == 0:
        return None, partial
    return _figure(summary.get("partial_energy_mwh" if partial else "energy_mwh")), partial


def _figure(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(type(value).__name__)
    figure = float(value)
    if not isfinite(figure):
        raise ValueError(figure)
    return figure


def _instant(stamp: str) -> datetime:
    parsed = datetime.fromisoformat(stamp)
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _collected_at(result: dict[str, Any] | None) -> datetime | None:
    stamp = (result or {}).get("provenance", {}).get("collected_at")
    return _instant(stamp) if stamp is not None else None


def _affected(scenario: dict[str, Any] | None) -> Affected | None:
    if scenario is None:
        return None
    total, partial = _energy(scenario["result"])
    return Affected(status=scenario["status"], total_mwh=total, partial=partial)


def _forecast_rows(
    result: dict[str, Any] | None, scenario: dict[str, Any] | None, *, mixed: bool
) -> tuple[ForecastRow, ...]:
    if result is None:
        return ()
    affected = (
        {row["start"]: _figure(row.get("energy_mwh")) for row in scenario["result"]["intervals"]}
        if scenario is not None
        else {}
    )
    rows = tuple(
        ForecastRow(
            start=_instant(row["start"]),
            end=_instant(row["end"]),
            mwh=_figure(row.get("energy_mwh")),
            affected_mwh=affected.get(row["start"]),
            sources=_sources(row) if mixed else None,
        )
        for row in result["intervals"]
    )
    return rows if any(row.mwh is not None or row.affected_mwh is not None for row in rows) else ()


def _sources(row: dict[str, Any]) -> tuple[str, ...] | None:
    kinds: list[str] | None = row.get("source_kinds")
    return tuple(kinds) if kinds is not None else None


def _production_days(plant: Plant, today: date, now: datetime) -> tuple[ProductionDay, ...]:
    first, last = today - timedelta(days=PRODUCTION_DAYS_BEFORE), today - timedelta(days=1)
    try:
        return _answered(native_production_days(plant, first, last, now))
    except DamagedStoredDataError:
        zone = production_timezone(plant)
        return tuple(
            _production_day(plant, today - timedelta(days=offset), now, zone)
            for offset in range(PRODUCTION_DAYS_BEFORE, 0, -1)
        )


def _production_day(plant: Plant, day: date, now: datetime, zone: str) -> ProductionDay:
    try:
        [answered] = _answered(native_production_days(plant, day, day, now))
    except DamagedStoredDataError as damage:
        log_fault("plant", plant.pk, day, "days", damage)
        return ProductionDay(day, zone, None, None, False, ())
    return answered


def _answered(production: NativeProduction) -> tuple[ProductionDay, ...]:
    return tuple(
        ProductionDay(
            date=day.date,
            timezone=production.timezone,
            daylight_windows=tuple(
                DaylightWindow(start, end) for start, end in day.daylight_windows
            ),
            total_mwh=day.total_mwh,
            complete=day.complete,
            rows=_with_figures(tuple(_production_row(slot) for slot in day.slots)),
        )
        for day in production.days
    )


def _production_row(slot: NativeSlot) -> ProductionRow:
    value = slot.effective
    return ProductionRow(
        start=slot.starts_at,
        end=slot.ends_at,
        mwh=value["energy_mwh"] if value else None,
        quality=value["quality"] if value else None,
        source=value["source"] if value else None,
        provisional=value["provisional"] if value else None,
    )


def _with_figures(rows: tuple[ProductionRow, ...]) -> tuple[ProductionRow, ...]:
    return rows if any(row.mwh is not None for row in rows) else ()
