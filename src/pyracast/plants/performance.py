from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext

from pyracast.accounts.authorization import tenant_membership
from pyracast.db import read_snapshot
from pyracast.forecasts.faults import CALCULATION_FAULTS, log_fault, stored_data
from pyracast.forecasts.outlook import Source
from pyracast.forecasts.selection import day_total
from pyracast.plants.day_reason import DayReason
from pyracast.plants.forecast_choice import (
    DayForecasts,
    best_forecast,
    saved_forecasts,
)
from pyracast.plants.issue_choice import Chosen, chosen_days
from pyracast.plants.method_outlook import Issue, method_result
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


def plant_production_comparison(
    actor: User,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    data_source: Source = "forecast",
) -> dict[str, Any]:
    with read_snapshot():
        tenant_membership(actor, tenant_id)
        region = Region.objects.active().get(pk=region_id, tenant_id=tenant_id)
        plant = Plant.objects.get(pk=plant_id, region=region)
        plant.region = region
        return production_comparison(
            plant, start_date=start_date, end_date=end_date, data_source=data_source
        )


def production_comparison(
    plant: Plant,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    data_source: Source = "forecast",
) -> dict[str, Any]:
    now = timezone.now()
    first, last = _validated_range(start_date, end_date, plant_today(plant, now))
    with stored_data("plant", plant.pk, first, "production"):
        production = native_production_days(plant, first, last, now)
    figures = (
        _forecast_figures(plant, first, last, production.days, now)
        if data_source == "forecast"
        else _satellite_figures(plant, first, last, production.days, now)
    )
    days = [_day(row, figures[row.date]) for row in production.days]
    return {
        "plant_id": plant.pk,
        "configuration_id": plant.current_configuration_id,
        "timezone": production.timezone,
        "start_date": first,
        "end_date": last,
        "evaluated_at": now,
        "data_source": data_source,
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
        raise ValidationError(
            gettext("Choose a date range of 1 to 90 days, before today and within the past year.")
        )
    return start, end


def _forecast_figures(
    plant: Plant,
    first: date,
    last: date,
    production: tuple[NativeProductionDay, ...],
    now: datetime,
) -> dict[date, Figure]:
    totals = {day.date: day.total_mwh for day in production}
    issued = chosen_days(plant, first, last, now=now, production=totals.get, mode="best")
    saved = saved_forecasts(
        plant, first, last, RESOLUTION_MINUTES, now, excluded_days=issued.keys()
    )
    return {
        row.date: (
            _method_figure(plant, row.date, issued[row.date])
            if row.date in issued
            else _forecast_figure(saved[row.date], row.total_mwh)
        )
        for row in production
    }


def _method_figure(plant: Plant, day: date, selected: Chosen) -> Figure:
    issue = selected.issue
    if issue is None:
        return Figure(None, DayReason.FORECAST_NOT_AVAILABLE)
    try:
        result, provenance = method_result(issue, RESOLUTION_MINUTES)
        total = day_total(result)
    except CALCULATION_FAULTS as error:
        log_fault("plant", plant.pk, day, "performance", error)
        return Figure(None, DayReason.INVALID_FORECAST_DATA)
    return Figure(
        total,
        DayReason.INVALID_FORECAST_DATA if total is None else None,
        IssuedForecast(provenance),
    )


def _forecast_figure(forecasts: DayForecasts, production_mwh: float | None) -> Figure:
    best = best_forecast(forecasts, production_mwh)
    if isinstance(best.shown, DayReason):
        return Figure(None, best.shown)
    return Figure(
        best.total_mwh,
        DayReason.INVALID_FORECAST_DATA if best.total_mwh is None else None,
        SavedForecast(best.shown.snapshot_id, best.shown.calibration_id),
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


def _day(production: NativeProductionDay, figure: Figure) -> dict[str, Any]:
    measured, predicted = production.total_mwh, figure.energy_mwh
    error = predicted - measured if measured is not None and predicted is not None else None
    source = figure.source
    return {
        "date": production.date,
        "status": "missing" if error is None else "matched",
        "reason": DayReason.INCOMPLETE_OR_INVALID_DAY if measured is None else figure.reason,
        "forecast_id": source.forecast_id if isinstance(source, SavedForecast) else None,
        "calibration_id": source.calibration_id
        if isinstance(source, SavedForecast | SatelliteFigure)
        else None,
        "issue": source.issue if isinstance(source, IssuedForecast) else None,
        "measured_energy_mwh": measured,
        "predicted_energy_mwh": predicted,
        "error_mwh": error,
        "provisional_production": any(
            slot.effective is not None and slot.effective["provisional"]
            for slot in production.slots
        ),
    }


def _accuracy(matched: list[dict[str, Any]]) -> dict[str, Any]:
    errors = [day["error_mwh"] for day in matched]
    measured = sum(day["measured_energy_mwh"] for day in matched)
    return {
        "matched_days": len(matched),
        "relative_error": sum(abs(error) for error in errors) / measured if measured else None,
        "daily_mae_mwh": sum(abs(error) for error in errors) / len(errors) if errors else None,
        "daily_bias_mwh": sum(errors) / len(errors) if errors else None,
    }
