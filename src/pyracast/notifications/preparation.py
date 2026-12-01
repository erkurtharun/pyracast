from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import cast
from zoneinfo import ZoneInfo

from pyracast.notifications.mail import message_payload, render_message
from pyracast.notifications.models import NotificationDelivery, PreparedMessageKind
from pyracast.notifications.presentation import STALE_AFTER, report_summary
from pyracast.notifications.reminder_slot import method_waiting, update_slot
from pyracast.notifications.report_data import report_context, report_plant
from pyracast.plants.issued_forecasts import issued_days
from pyracast.plants.models import MethodIssue, Plant


@dataclass(frozen=True, slots=True)
class PreparedForecast:
    issue: MethodIssue | None
    kind: PreparedMessageKind
    context: dict[str, object]


def _days(delivery: NotificationDelivery) -> tuple[date, date]:
    today = delivery.scheduled_for.astimezone(ZoneInfo(delivery.binding.timezone)).date()
    return today, today + timedelta(days=1)


def compose(
    delivery: NotificationDelivery, now: datetime, *, plant: Plant | None = None
) -> PreparedForecast:
    today, tomorrow = _days(delivery)
    plant = plant if plant is not None else report_plant(delivery)
    days = (
        issued_days(
            plant.pk,
            today,
            tomorrow,
            known_by=min(now, delivery.preparation_deadline),
            slot_until=delivery.scheduled_for,
        )
        if plant is not None
        else {}
    )
    selection = days.get(tomorrow)
    issue = selection.issue if selection is not None else None
    kind = (
        PreparedMessageKind.UNAVAILABLE
        if issue is None
        else PreparedMessageKind.CURRENT
        if now - issue.issued_at <= STALE_AFTER and issue.slot_at == update_slot(delivery)
        else PreparedMessageKind.SAVED_COMPLETE
    )
    return PreparedForecast(issue, kind, report_context(delivery, days, plant=plant))


def prepare_delivery(delivery: NotificationDelivery, now: datetime) -> bool:
    if delivery.prepared_message is not None:
        return True
    plant = report_plant(delivery)
    if plant is not None and method_waiting(delivery, plant.pk, now):
        delivery.available_at = min(now + timedelta(seconds=30), delivery.preparation_deadline)
        delivery.save(update_fields=("available_at",))
        return False
    _freeze(delivery, compose(delivery, now, plant=plant), now)
    return True


def _freeze(
    delivery: NotificationDelivery,
    prepared: PreparedForecast,
    prepared_at: datetime,
) -> None:
    delivery.snapshot, delivery.method_issue = None, prepared.issue
    context = prepared.context
    tomorrow = cast(list[dict[str, object]], context["days"])[1]
    normal = cast(dict[str, object] | None, tomorrow["normal"])
    payload: dict[str, object] = dict(
        message_payload(render_message(delivery, context, prepared_at=prepared_at))
    )
    payload["report_context"] = context
    delivery.prepared_message = payload
    delivery.forecast_kind = prepared.kind
    delivery.forecast_complete = report_summary(normal).get("energy_mwh") is not None
    delivery.prepared_at = prepared_at
    NotificationDelivery.objects.filter(
        pk=delivery.pk, prepared_message__isnull=True, attempts=0
    ).update(
        snapshot=None,
        method_issue=delivery.method_issue,
        prepared_message=payload,
        forecast_kind=delivery.forecast_kind,
        forecast_complete=delivery.forecast_complete,
        prepared_at=prepared_at,
    )
