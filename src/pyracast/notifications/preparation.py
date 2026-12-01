from collections.abc import Callable
from copy import copy
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import cast
from zoneinfo import ZoneInfo

from django.db.models import Q

from pyracast.forecasts.models import (
    CollectionEndpoint,
    CollectionJob,
    CollectionJobStatus,
    ForecastSnapshot,
)
from pyracast.forecasts.projections import saved_day_payload
from pyracast.notifications.mail import build_message, message_payload
from pyracast.notifications.models import NotificationDelivery, PreparedMessageKind
from pyracast.notifications.presentation import report_summary
from pyracast.notifications.reminder_slot import collection_slot, method_waiting, update_slot
from pyracast.notifications.report_data import report_plant, saved_report_context
from pyracast.notifications.sources import eligible_saved_forecasts, saved_report_results
from pyracast.plants.issued_forecasts import MethodDay, day_issue, published_series_by_day
from pyracast.plants.models import ForecastSeries, MethodIssue, Plant


@dataclass(frozen=True, slots=True)
class PreparedForecast:
    snapshot: ForecastSnapshot | None
    issue: MethodIssue | None
    kind: PreparedMessageKind
    results: list[dict[str, object] | None]
    context: dict[str, object]


def _days(delivery: NotificationDelivery) -> tuple[date, date]:
    today = delivery.scheduled_for.astimezone(ZoneInfo(delivery.binding.timezone)).date()
    return today, today + timedelta(days=1)


def _waiting(
    delivery: NotificationDelivery, now: datetime, plant: Plant | None, series: ForecastSeries
) -> bool:
    deadline = delivery.preparation_deadline
    if now >= deadline:
        return False
    jobs = list(
        CollectionJob.objects.filter(
            binding=delivery.binding,
            endpoint__in=(CollectionEndpoint.FORECASTS, CollectionEndpoint.ESTIMATED_ACTUALS),
            reference_import__isnull=True,
            scheduled_for=delivery.scheduled_for,
        )
    )
    if any(
        job.status
        in {CollectionJobStatus.PENDING, CollectionJobStatus.RUNNING, CollectionJobStatus.RETRY}
        and (job.status != CollectionJobStatus.RETRY or job.available_at < deadline)
        for job in jobs
    ):
        return True
    if not any(job.endpoint == CollectionEndpoint.FORECASTS for job in jobs) and collection_slot(
        delivery
    ):
        return True
    return (
        plant is not None
        and series != ForecastSeries.SOLCAST
        and method_waiting(delivery, plant.pk, now)
    )


def _solcast_source(
    delivery: NotificationDelivery, tomorrow: date, cutoff: datetime
) -> tuple[ForecastSnapshot | None, PreparedMessageKind]:
    partial: ForecastSnapshot | None = None
    snapshot: ForecastSnapshot | None = None
    for candidate in (
        eligible_saved_forecasts(delivery, cutoff)
        .filter(
            Q(forecastresult__daily_payloads__has_key=tomorrow.isoformat())
            | Q(forecastresult__payload__local_date=tomorrow.isoformat())
        )
        .defer("raw_payload", "normalized_intervals")
    ):
        result = saved_day_payload(candidate, tomorrow)
        if result is None:
            continue
        if result["complete"] is True:
            snapshot = candidate
            break
        if partial is None and cast(float, result["valid_coverage_seconds"]) > 0:
            partial = candidate
    kind = (
        PreparedMessageKind.CURRENT
        if snapshot
        and snapshot.job.scheduled_for == delivery.scheduled_for
        and snapshot.job.endpoint == CollectionEndpoint.FORECASTS
        and snapshot.job.reference_import_id is None
        else PreparedMessageKind.SAVED_COMPLETE
        if snapshot
        else PreparedMessageKind.SAVED_PARTIAL
        if partial
        else PreparedMessageKind.UNAVAILABLE
    )
    return snapshot or partial, kind


def compose(
    delivery: NotificationDelivery,
    now: datetime,
    series_for: Callable[[date], ForecastSeries],
    *,
    plant: Plant | None = None,
) -> PreparedForecast:
    today, tomorrow = _days(delivery)
    cutoff = min(now, delivery.preparation_deadline)
    plant = plant if plant is not None else report_plant(delivery)
    methods = {}
    if plant is not None:
        for day in (today, tomorrow):
            series = series_for(day)
            if series != ForecastSeries.SOLCAST:
                issue = day_issue(
                    plant.pk, series, day, known_by=cutoff, slot_until=delivery.scheduled_for
                )
                methods[day] = MethodDay(series, issue)
    tomorrow_method = methods.get(tomorrow)
    if tomorrow_method is None:
        snapshot, kind = _solcast_source(delivery, tomorrow, cutoff)
        issue = None
    else:
        snapshot, issue = None, tomorrow_method.issue
        kind = (
            PreparedMessageKind.UNAVAILABLE
            if issue is None
            else PreparedMessageKind.CURRENT
            if issue.slot_at == update_slot(delivery)
            else PreparedMessageKind.SAVED_COMPLETE
        )
    source = copy(delivery)
    source.snapshot = snapshot
    if today in methods:
        results = [None, saved_day_payload(snapshot, tomorrow) if snapshot is not None else None]
    else:
        if tomorrow_method is not None:
            source.snapshot, _ = _solcast_source(delivery, tomorrow, cutoff)
        results = saved_report_results(source, cutoff)
        if tomorrow_method is not None:
            results[1] = None
    context = saved_report_context(source, available_at=now, methods=methods, plant=plant)
    return PreparedForecast(snapshot, issue, kind, results, context)


def prepare_delivery(delivery: NotificationDelivery, now: datetime) -> bool:
    if delivery.prepared_message is not None:
        return True
    today, tomorrow = _days(delivery)
    plant = report_plant(delivery)
    series = (
        dict.fromkeys((today, tomorrow), ForecastSeries.SOLCAST)
        if plant is None
        else published_series_by_day(plant.pk, today, tomorrow)
    )
    if _waiting(delivery, now, plant, series[tomorrow]):
        delivery.available_at = min(now + timedelta(seconds=30), delivery.preparation_deadline)
        delivery.save(update_fields=("available_at",))
        return False
    _freeze(delivery, compose(delivery, now, series.__getitem__, plant=plant), now)
    return True


def _freeze(
    delivery: NotificationDelivery,
    prepared: PreparedForecast,
    prepared_at: datetime,
) -> None:
    delivery.snapshot, delivery.method_issue = prepared.snapshot, prepared.issue
    context, results = prepared.context, prepared.results
    electrical = context["plant_id"] is not None
    tomorrow = cast(list[dict[str, object]], context["days"])[1]
    result = cast(dict[str, object] | None, tomorrow["normal"]) if electrical else results[1]
    unit = "mwh" if electrical else "kwh_m2"
    payload: dict[str, object] = dict(
        message_payload(
            build_message(delivery, results, prepared_at=prepared_at, report_context=context)
        )
    )
    payload.update(results=results, report_context=context)
    delivery.prepared_message = payload
    delivery.forecast_kind = prepared.kind
    delivery.forecast_complete = report_summary(result).get(f"energy_{unit}") is not None
    delivery.prepared_at = prepared_at
    NotificationDelivery.objects.filter(
        pk=delivery.pk, prepared_message__isnull=True, attempts=0
    ).update(
        snapshot=delivery.snapshot,
        method_issue=delivery.method_issue,
        prepared_message=payload,
        forecast_kind=delivery.forecast_kind,
        forecast_complete=delivery.forecast_complete,
        prepared_at=prepared_at,
    )
