from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from math import fsum, isfinite
from typing import Any
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext

from pyracast.accounts.authorization import tenant_membership
from pyracast.accounts.models import WorkspaceRole
from pyracast.db import read_snapshot
from pyracast.errors import UNKNOWN_FORECAST_TIME
from pyracast.forecasts.faults import CALCULATION_FAULTS, log_fault, stored_data
from pyracast.forecasts.selection import ForecastOption, day_total, update_times
from pyracast.plants.compared_hours import (
    ComparedHour,
    compared_hours,
    finite_mean,
    hourly_accuracy,
)
from pyracast.plants.day_reason import DayReason
from pyracast.plants.issue_choice import choose
from pyracast.plants.issued_forecasts import (
    comparison_issues_by_id,
    issue_options,
    retrospective_options,
)
from pyracast.plants.method_outlook import Issue, past_method_issue, retrospective_value
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, Plant, PlantConfiguration
from pyracast.plants.plan_comparison import (
    AutomaticPlanForecasts,
    PlanMode,
    PlanReplayVerifier,
    PlanSource,
    plan_comparison,
)
from pyracast.plants.plan_source import OfficialPlanRead
from pyracast.plants.production import (
    NativeProductionDay,
    native_production_days,
    plant_today,
)
from pyracast.regions.models import Region

# Days are compared at the forecast screen's default resolution, so they compare its figures.
RESOLUTION_MINUTES = 60
# Meter data usually arrives two days late.
DEFAULT_WINDOW_DAYS = 7


@dataclass(frozen=True)
class Figure:
    energy_mwh: float | None
    reason: DayReason | None = None
    issue: Issue | None = None
    forecast_slot_at: datetime | None = None
    intervals: tuple[dict[str, Any], ...] = ()


def plant_production_comparison(
    actor: User,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    verify_plan_replays: PlanReplayVerifier,
    official_plan_read: OfficialPlanRead | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    forecast_time: time | None = None,
    plan_mode: PlanMode = "live",
    plan_source: PlanSource | None = None,
) -> dict[str, Any]:
    with read_snapshot():
        membership = tenant_membership(actor, tenant_id)
        region = Region.objects.active().get(pk=region_id, tenant_id=tenant_id)
        plants = Plant.objects.select_related("current_configuration__binding__provider_account")
        plant = plants.get(pk=plant_id, region=region)
        plant.region = region
        return production_comparison(
            plant,
            configuration=plant.current_configuration,
            verify_plan_replays=verify_plan_replays,
            official_plan_read=official_plan_read,
            start_date=start_date,
            end_date=end_date,
            forecast_time=forecast_time,
            plan_mode=plan_mode,
            plan_source=plan_source,
            include_costs=membership.role == WorkspaceRole.ADMIN,
        )


def production_comparison(
    plant: Plant,
    *,
    configuration: PlantConfiguration | None = None,
    verify_plan_replays: PlanReplayVerifier,
    official_plan_read: OfficialPlanRead | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    forecast_time: time | None = None,
    plan_mode: PlanMode = "live",
    plan_source: PlanSource | None = None,
    include_costs: bool = False,
) -> dict[str, Any]:
    now = timezone.now()
    today = plant_today(plant, now)
    first, last = _validated_range(start_date, end_date, today)
    with stored_data("plant", plant.pk, first, "production"):
        production = native_production_days(plant, first, last, now, configuration=configuration)
    production_totals = {row.date: row.total_mwh for row in production.days}
    zone = ZoneInfo(plant.region.timezone)

    def pick_forecast(day: date, options: tuple[ForecastOption, ...]) -> int | None:
        return choose(
            options,
            day="past",
            mode="auto",
            forecast_id=None,
            production_mwh=production_totals.get(day),
            at=forecast_time,
            zone=zone,
        ).forecast_id

    figures, forecast_options = _forecast_figures(
        plant, tuple(production_totals), now, today, forecast_time, pick_forecast
    )
    if start_date is None:
        selected = next(
            (
                day
                for day in reversed(production.days)
                if _daily_error(day, figures[day.date]) is not None
            ),
            production.days[-1],
        )
        first = last = selected.date
        production = replace(production, days=(selected,))
        figures = {first: figures[first]}
        forecast_options = {first: forecast_options.get(first, ())}
    times = update_times(
        (option for options in forecast_options.values() for option in options), zone
    )
    if forecast_time is not None and forecast_time not in times:
        raise ValidationError({"forecast_time": [UNKNOWN_FORECAST_TIME]})
    plan_summary, plan_days = plan_comparison(
        plant,
        production,
        now,
        plan_mode,
        verify_plan_replays,
        source=plan_source,
        include_costs=include_costs,
        official_read=official_plan_read,
        automatic_forecasts=AutomaticPlanForecasts(
            forecast_options, forecast_time, zone, pick_forecast
        )
        if plan_mode == "automatic"
        else None,
    )
    days = [
        _day(plant.pk, row, figures[row.date]) | {"plan_comparison": plan_days.get(row.date)}
        for row in production.days
    ]
    return {
        "plant_id": plant.pk,
        "plant_name": plant.name,
        "configuration_id": plant.current_configuration_id,
        "timezone": production.timezone,
        "start_date": first,
        "end_date": last,
        "evaluated_at": now,
        "forecast_time": forecast_time.isoformat(timespec="minutes")
        if forecast_time is not None
        else None,
        "forecast_times": [clock.isoformat(timespec="minutes") for clock in times],
        "requested_days": len(days),
        **_accuracy(days),
        "plan_comparison": plan_summary,
        "days": days,
    }


def _validated_range(start: date | None, end: date | None, today: date) -> tuple[date, date]:
    if (start is None) != (end is None):
        raise ValidationError(gettext("Enter both the start and the end date."))
    if start is None or end is None:
        yesterday = today - timedelta(days=1)
        return today - timedelta(days=DEFAULT_WINDOW_DAYS), yesterday
    # The following year's anniversary is exclusive. With a February 29 start this includes
    # February 28 of the following year.
    years = end.year - start.year
    within_year = years == 0 or (years == 1 and (end.month, end.day) < (start.month, start.day))
    if not (start <= end < today and within_year):
        message = gettext("Choose a date range of up to one year ending before today.")
        raise ValidationError({"start_date": [message]})
    return start, end


def _forecast_figures(
    plant: Plant,
    dates: tuple[date, ...],
    now: datetime,
    today: date,
    forecast_time: time | None,
    pick_forecast: Callable[[date, tuple[ForecastOption, ...]], int | None],
) -> tuple[dict[date, Figure], dict[date, tuple[ForecastOption, ...]]]:
    historical = retrospective_options(plant.pk, dates[0], dates[-1], today, known_by=now)
    available = historical | issue_options(plant.pk, dates, known_by=now, today=today)
    selected: dict[date, int] = {}
    for day, options in available.items():
        if (forecast_id := pick_forecast(day, options)) is not None:
            selected[day] = forecast_id
    issues = comparison_issues_by_id(plant.pk, set(selected.values()))
    missing = (
        DayReason.FORECAST_NOT_AVAILABLE if forecast_time is None else DayReason.NO_FORECAST_AT_TIME
    )
    return (
        dict.fromkeys(dates, Figure(None, missing))
        | {day: _method_figure(issues[pk]) for day, pk in selected.items()},
        available,
    )


def _method_figure(issue: MethodIssue) -> Figure:
    try:
        public_issue: Issue | None = None
        if issue.origin == MethodIssueOrigin.RETROSPECTIVE:
            result = retrospective_value(issue, RESOLUTION_MINUTES)
        else:
            result, public_issue, _ = past_method_issue(issue, RESOLUTION_MINUTES)
        total = day_total(result)
        if total is not None and total < 0:
            raise ValueError("Stored forecast energy must be nonnegative.")
    except CALCULATION_FAULTS as error:
        log_fault("plant", issue.plant_id, issue.target_date, "performance", error)
        return Figure(None, DayReason.INVALID_FORECAST_DATA)
    return Figure(
        total,
        DayReason.INVALID_FORECAST_DATA if total is None else None,
        public_issue,
        forecast_slot_at=issue.slot_at,
        intervals=tuple(result["intervals"]),
    )


def _forecast_hours(
    plant_id: int, production: NativeProductionDay, intervals: tuple[dict[str, Any], ...]
) -> tuple[ComparedHour, ...]:
    try:
        hours = compared_hours(intervals, production)
    except CALCULATION_FAULTS as error:
        log_fault("plant", plant_id, production.date, "performance", error)
        return ()
    return hours if any(hour.predicted_energy_mwh is not None for hour in hours) else ()


def _daily_error(production: NativeProductionDay, figure: Figure) -> float | None:
    measured, predicted = production.total_mwh, figure.energy_mwh
    return predicted - measured if measured is not None and predicted is not None else None


def _day(plant_id: int, production: NativeProductionDay, figure: Figure) -> dict[str, Any]:
    measured, predicted = production.total_mwh, figure.energy_mwh
    error = _daily_error(production, figure)
    return {
        "date": production.date,
        "status": "missing" if error is None else "matched",
        "reason": DayReason.INCOMPLETE_OR_INVALID_DAY if measured is None else figure.reason,
        "issue": figure.issue,
        "forecast_slot_at": figure.forecast_slot_at,
        "measured_energy_mwh": measured,
        "predicted_energy_mwh": predicted,
        "error_mwh": error,
        "provisional_production": any(
            slot.effective is not None and slot.effective["provisional"]
            for slot in production.slots
        ),
        "hours": _forecast_hours(plant_id, production, figure.intervals)
        if figure.intervals
        else (),
    }


def _energy_difference_ratio(
    absolute_errors: list[float], daily_maxima: list[float]
) -> float | None:
    try:
        total = fsum(daily_maxima)
    except OverflowError:
        # Scaling both sums by a power of two above the term count prevents overflow.
        scale = 1 << len(daily_maxima).bit_length()
        return fsum(error / scale for error in absolute_errors) / fsum(
            energy / scale for energy in daily_maxima
        )
    return fsum(absolute_errors) / total if total else None


def _accuracy(days: list[dict[str, Any]]) -> dict[str, Any]:
    matched = [day for day in days if day["status"] == "matched"]
    errors: list[float] = [day["error_mwh"] for day in matched]
    absolute_errors = [abs(error) for error in errors]
    daily_maxima: list[float] = [
        max(day["measured_energy_mwh"], day["predicted_energy_mwh"]) for day in matched
    ]
    measured = finite_mean([day["measured_energy_mwh"] for day in matched])
    mae = finite_mean(absolute_errors)
    relative_error = mae / measured if mae is not None and measured else None
    if relative_error is not None and not isfinite(relative_error):
        relative_error = None
    return {
        "matched_days": len(matched),
        "relative_error": relative_error,
        "daily_energy_difference_ratio": _energy_difference_ratio(absolute_errors, daily_maxima),
        "daily_mae_mwh": mae,
        "daily_bias_mwh": finite_mean(errors),
        **hourly_accuracy(hour for day in days for hour in day["hours"]),
    }
