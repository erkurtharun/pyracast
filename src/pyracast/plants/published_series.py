from datetime import date

from django.db.models import QuerySet

from .models import ForecastSeries, PublishedSeries


def _applicable(plant_id: int, day: date) -> QuerySet[PublishedSeries]:
    return PublishedSeries.objects.filter(plant_id=plant_id, first_day__lte=day).order_by(
        "-recorded_at", "-pk"
    )


def published_series(plant_id: int, day: date) -> ForecastSeries:
    series = _applicable(plant_id, day).values_list("series", flat=True).first()
    return ForecastSeries(series) if series is not None else ForecastSeries.SOLCAST


def published_series_by_day(plant_id: int, first: date, last: date) -> dict[date, ForecastSeries]:
    if first > last:
        return {}
    start, end = first.toordinal(), last.toordinal() + 1
    days: dict[date, ForecastSeries] = dict.fromkeys(
        (date.fromordinal(day) for day in range(start, end)), ForecastSeries.SOLCAST
    )
    for effective, series in _applicable(plant_id, last).values_list("first_day", "series"):
        boundary = max(start, effective.toordinal())
        days.update((date.fromordinal(day), ForecastSeries(series)) for day in range(boundary, end))
        end = min(end, boundary)
    return days
