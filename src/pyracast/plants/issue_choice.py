from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, tzinfo
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError

from pyracast.errors import UNKNOWN_FORECAST
from pyracast.forecasts.selection import (
    Day,
    ForecastOption,
    ForecastSelection,
    RequestedMode,
    automatic_selection,
    best_selection,
    day_of,
    live_selection,
    manual_selection,
    timed_selection,
)
from pyracast.plants.issued_forecasts import issue_options, issues_by_id, published_series_by_day
from pyracast.plants.models import ForecastSeries, MethodIssue, Plant
from pyracast.plants.production import plant_today


@dataclass(frozen=True, slots=True)
class Chosen:
    issue: MethodIssue | None
    selection: ForecastSelection | None


def chosen_forecast(options: tuple[ForecastOption, ...], forecast_id: int) -> ForecastSelection:
    selection = manual_selection(options, forecast_id)
    if selection is None:
        raise ValidationError({"forecast_id": [UNKNOWN_FORECAST]})
    return selection


def choose(
    options: tuple[ForecastOption, ...],
    *,
    day: Day,
    mode: RequestedMode,
    forecast_id: int | None,
    production_mwh: float | None,
    at: time | None,
    zone: tzinfo,
) -> ForecastSelection:
    if forecast_id is not None:
        return chosen_forecast(options, forecast_id)
    if at is not None:
        return timed_selection(options, at, zone)
    if day != "past":
        return live_selection(options, options[:1])
    if mode == "best":
        return best_selection(options, production_mwh)
    return automatic_selection(options, production_mwh)


def chosen_days(
    plant: Plant,
    first: date,
    last: date,
    *,
    now: datetime,
    production: Callable[[date], float | None],
    mode: RequestedMode = "auto",
    forecast_id: int | None = None,
    at: time | None = None,
) -> dict[date, Chosen]:
    method_days = [
        day
        for day, series in published_series_by_day(plant.pk, first, last).items()
        if series is ForecastSeries.OPEN_BLEND_V2
    ]
    if not method_days:
        return {}
    today = plant_today(plant, now)
    zone = ZoneInfo(plant.region.timezone)
    available = issue_options(plant.pk, method_days, known_by=now, today=today)
    selected = {}
    for target in method_days:
        options = available.get(target, ())
        if options or forecast_id is not None:
            day = day_of(target, today)
            selected[target] = choose(
                options,
                day=day,
                mode=mode,
                forecast_id=forecast_id,
                production_mwh=production(target)
                if day == "past" and forecast_id is None and at is None
                else None,
                at=at,
                zone=zone,
            )
    issues = issues_by_id(
        plant.pk,
        {
            selection.forecast_id
            for selection in selected.values()
            if selection.forecast_id is not None
        },
    )
    return dict.fromkeys(method_days, Chosen(None, None)) | {
        target: Chosen(
            issues[selection.forecast_id] if selection.forecast_id is not None else None,
            selection,
        )
        for target, selection in selected.items()
    }
