from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext

from pyracast.accounts.authorization import tenant_membership
from pyracast.db import read_snapshot
from pyracast.errors import UNKNOWN_FORECAST_TIME
from pyracast.forecasts.faults import CALCULATION_FAULTS, log_fault, stored_data
from pyracast.forecasts.outlook import Source
from pyracast.forecasts.selection import SelectionRule, day_total, update_times
from pyracast.plants.compared_hours import ComparedHour, compared_hours, hourly_accuracy
from pyracast.plants.day_reason import DayReason
from pyracast.plants.forecast_choice import (
    DayForecasts,
    automatic_past_day,
    saved_forecasts,
)
from pyracast.plants.issue_choice import Chosen, chosen_days
from pyracast.plants.method_outlook import Issue, past_method_issue
from pyracast.plants.models import Plant
from pyracast.plants.production import (
    NativeProductionDay,
    native_production_days,
    plant_today,
)
from pyracast.plants.satellite_data import SatelliteData, satellite_data, satellite_result
from pyracast.regions.models import Region

# Days are compared at the forecast screen's default resolution, so they compare its figures.
RESOLUTION_MINUTES = 60


@dataclass(frozen=True)
class SavedForecast:
    forecast_id: int
    calibration_id: int | None


@dataclass(frozen=True)
class IssuedForecast:
    issue: Issue


@dataclass(frozen=True)
class SatelliteFigure:
    calibration_id: int | None


type FigureSource = SavedForecast | IssuedForecast | SatelliteFigure


@dataclass(frozen=True)
class Figure:
    energy_mwh: float | None
    reason: DayReason | None = None
    source: FigureSource | None = None
    rule: SelectionRule | None = None
    intervals: tuple[dict[str, Any], ...] = ()


def plant_production_comparison(
    actor: User,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    data_source: Source = "forecast",
    forecast_time: time | None = None,
) -> dict[str, Any]:
    with read_snapshot():
        tenant_membership(actor, tenant_id)
        region = Region.objects.active().get(pk=region_id, tenant_id=tenant_id)
        plant = Plant.objects.get(pk=plant_id, region=region)
        plant.region = region
        return production_comparison(
            plant,
            start_date=start_date,
            end_date=end_date,
            data_source=data_source,
            forecast_time=forecast_time,
        )


def production_comparison(
    plant: Plant,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    data_source: Source = "forecast",
    forecast_time: time | None = None,
) -> dict[str, Any]:
    now = timezone.now()
    first, last = _validated_range(start_date, end_date, plant_today(plant, now))
    if forecast_time is not None and data_source != "forecast":
        raise ValidationError({"forecast_time": [UNKNOWN_FORECAST_TIME]})
    with stored_data("plant", plant.pk, first, "production"):
        production = native_production_days(plant, first, last, now)
    times: tuple[time, ...] = ()
    if data_source == "forecast":
        figures, times = _forecast_figures(plant, first, last, production.days, now, forecast_time)
    else:
        figures = _satellite_figures(plant, first, last, production.days, now)
    days = [_day(plant.pk, row, figures[row.date]) for row in production.days]
    return {
        "plant_id": plant.pk,
        "configuration_id": plant.current_configuration_id,
        "timezone": production.timezone,
        "start_date": first,
        "end_date": last,
        "evaluated_at": now,
        "data_source": data_source,
        "forecast_time": forecast_time.isoformat(timespec="minutes")
        if forecast_time is not None
        else None,
        "forecast_times": [clock.isoformat(timespec="minutes") for clock in times],
        "requested_days": len(days),
        **_accuracy([day for day in days if day["status"] == "matched"]),
        "days": days,
    }


def _validated_range(start: date | None, end: date | None, today: date) -> tuple[date, date]:
    if (start is None) != (end is None):
        raise ValidationError(gettext("Enter both the start and the end date."))
    if start is None or end is None:
        end = today - timedelta(days=1)
        start = end - timedelta(days=29)
    if not 1 <= (end - start).days + 1 <= 90 or start < today - timedelta(days=366) or end >= today:
        message = gettext(
            "Choose a date range of 1 to 90 days, before today and within the past year."
        )
        raise ValidationError({"start_date": [message]})
    return start, end


def _forecast_figures(
    plant: Plant,
    first: date,
    last: date,
    production: tuple[NativeProductionDay, ...],
    now: datetime,
    forecast_time: time | None,
) -> tuple[dict[date, Figure], tuple[time, ...]]:
    totals = {day.date: day.total_mwh for day in production}
    issued = chosen_days(plant, first, last, now=now, production=totals.get, at=forecast_time)
    times = update_times(
        (
            option
            for selected in issued.values()
            if selected.selection is not None
            for option in selected.selection.options
        ),
        ZoneInfo(plant.region.timezone),
    )
    if forecast_time is not None:
        if forecast_time not in times:
            raise ValidationError({"forecast_time": [UNKNOWN_FORECAST_TIME]})
        figures = dict.fromkeys(totals, Figure(None, DayReason.NO_FORECAST_AT_TIME))
        figures.update(
            (day, _method_figure(plant, day, selected))
            for day, selected in issued.items()
            if selected.issue is not None
        )
        return figures, times

    saved = saved_forecasts(
        plant, first, last, RESOLUTION_MINUTES, now, excluded_days=issued.keys()
    )
    figures = {
        row.date: (
            _method_figure(plant, row.date, issued[row.date])
            if row.date in issued
            else _forecast_figure(saved[row.date], row.total_mwh)
        )
        for row in production
    }
    return figures, times


def _method_figure(plant: Plant, day: date, selected: Chosen) -> Figure:
    issue = selected.issue
    rule = selected.selection.rule if selected.selection is not None else None
    if issue is None:
        return Figure(None, DayReason.FORECAST_NOT_AVAILABLE)
    try:
        result, provenance, _ = past_method_issue(issue, RESOLUTION_MINUTES)
        total = day_total(result)
    except CALCULATION_FAULTS as error:
        log_fault("plant", plant.pk, day, "performance", error)
        return Figure(None, DayReason.INVALID_FORECAST_DATA, rule=rule)
    return Figure(
        total,
        DayReason.INVALID_FORECAST_DATA if total is None else None,
        IssuedForecast(provenance),
        rule,
        intervals=tuple(result["intervals"]),
    )


def _forecast_figure(forecasts: DayForecasts, production_mwh: float | None) -> Figure:
    automatic = automatic_past_day(forecasts, production_mwh)
    if isinstance(automatic.shown, DayReason):
        return Figure(None, automatic.shown)
    return Figure(
        automatic.total_mwh,
        DayReason.INVALID_FORECAST_DATA if automatic.total_mwh is None else None,
        SavedForecast(automatic.shown.snapshot_id, automatic.shown.calibration_id),
        automatic.selection.rule,
    )


def _satellite_figures(
    plant: Plant,
    first: date,
    last: date,
    production: tuple[NativeProductionDay, ...],
    now: datetime,
) -> dict[date, Figure]:
    satellite = satellite_data(plant, first, last, now)
    return {row.date: _satellite_figure(plant, row.date, satellite) for row in production}


def _satellite_figure(plant: Plant, day: date, satellite: SatelliteData) -> Figure:
    try:
        chosen = satellite.day(day)
        result = satellite_result(chosen, day, RESOLUTION_MINUTES)
        total = day_total(result) if result is not None else None
    except CALCULATION_FAULTS as error:
        log_fault("plant", plant.pk, day, "performance", error)
        return Figure(None, DayReason.INVALID_FORECAST_DATA)
    if result is None:
        return Figure(None, DayReason.ESTIMATED_ACTUALS_NOT_AVAILABLE)
    source = SatelliteFigure(chosen.calibration.pk if chosen.calibration is not None else None)
    if total is None:
        return Figure(None, DayReason.INVALID_FORECAST_DATA, source)
    return Figure(total, source=source)


def _issued_hours(
    plant_id: int, production: NativeProductionDay, intervals: tuple[dict[str, Any], ...]
) -> tuple[ComparedHour, ...]:
    try:
        return compared_hours(intervals, production)
    except CALCULATION_FAULTS as error:
        log_fault("plant", plant_id, production.date, "performance", error)
        return ()


def _day(plant_id: int, production: NativeProductionDay, figure: Figure) -> dict[str, Any]:
    measured, predicted = production.total_mwh, figure.energy_mwh
    error = predicted - measured if measured is not None and predicted is not None else None
    source = figure.source
    issue = source.issue if isinstance(source, IssuedForecast) else None
    return {
        "date": production.date,
        "status": "missing" if error is None else "matched",
        "reason": DayReason.INCOMPLETE_OR_INVALID_DAY if measured is None else figure.reason,
        "forecast_id": source.forecast_id if isinstance(source, SavedForecast) else None,
        "calibration_id": source.calibration_id
        if isinstance(source, SavedForecast | SatelliteFigure)
        else None,
        "issue": issue,
        "rule": figure.rule,
        "measured_energy_mwh": measured,
        "predicted_energy_mwh": predicted,
        "error_mwh": error,
        "provisional_production": any(
            slot.effective is not None and slot.effective["provisional"]
            for slot in production.slots
        ),
        "hours": _issued_hours(plant_id, production, figure.intervals)
        if error is not None and issue is not None
        else (),
    }


def _accuracy(matched: list[dict[str, Any]]) -> dict[str, Any]:
    errors = [day["error_mwh"] for day in matched]
    measured = sum(day["measured_energy_mwh"] for day in matched)
    return {
        "matched_days": len(matched),
        "relative_error": sum(abs(error) for error in errors) / measured if measured else None,
        "daily_mae_mwh": sum(abs(error) for error in errors) / len(errors) if errors else None,
        "daily_bias_mwh": sum(errors) / len(errors) if errors else None,
        **hourly_accuracy(hour for day in matched for hour in day["hours"]),
    }
