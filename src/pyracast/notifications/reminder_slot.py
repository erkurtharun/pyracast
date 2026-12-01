from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from pyracast.forecasts.models import CollectionEndpoint, CollectionSchedule
from pyracast.forecasts.timing import forecast_timing, latest_forecast_slot
from pyracast.irradiance import local_day_bounds
from pyracast.local_time import local_slot
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.notifications.models import NotificationDelivery, NotificationDeliveryStatus

_UNSENT = (
    NotificationDeliveryStatus.SKIPPED,
    NotificationDeliveryStatus.CANCELLED,
    NotificationDeliveryStatus.FAILED,
)


def update_slot(delivery: NotificationDelivery) -> datetime | None:
    binding = delivery.binding
    timing = forecast_timing(
        binding, CollectionSchedule.objects.filter(region_id=binding.region_id).first()
    )
    if timing is None:
        return None
    return latest_forecast_slot(
        delivery.scheduled_for, binding.timezone, timing.times, timing.effective_from
    )


def collection_slot(delivery: NotificationDelivery) -> bool:
    return update_slot(delivery) == delivery.scheduled_for


def method_waiting(delivery: NotificationDelivery, plant_id: int, now: datetime) -> bool:
    deadline = delivery.preparation_deadline
    if now >= deadline or not collection_slot(delivery):
        return False
    job = MethodSlotJob.objects.filter(plant_id=plant_id, slot_at=delivery.scheduled_for).first()
    return (
        job is None
        or job.status in (SlotStatus.PENDING, SlotStatus.RUNNING)
        or (job.status == SlotStatus.RETRY and job.available_at < deadline)
    )


def missed_collection(delivery: NotificationDelivery) -> bool:
    """Whether the slot collects forecasts itself and tomorrow's forecast comes from another
    collection."""
    snapshot = delivery.snapshot
    if snapshot is None:
        return False
    job = snapshot.job
    own = (
        job.scheduled_for == delivery.scheduled_for
        and job.endpoint == CollectionEndpoint.FORECASTS
        and job.reference_import_id is None
    )
    return not own and collection_slot(delivery)


def missed_update(delivery: NotificationDelivery) -> bool:
    issue = delivery.method_issue
    if issue is None:
        return False
    slot = update_slot(delivery)
    return slot is not None and issue.slot_at < slot


def edition(delivery: NotificationDelivery) -> str | None:
    """The slot's plant-local clock when its day has more than one send: the slots already
    created and not ended unsent, with those the schedule can still create."""
    schedule = delivery.schedule
    zone = ZoneInfo(schedule.region.timezone)
    local = delivery.scheduled_for.astimezone(zone)
    start, end = local_day_bounds(local.date(), schedule.region.timezone)
    created = NotificationDelivery.objects.filter(
        schedule=schedule, scheduled_for__gte=start, scheduled_for__lt=end
    ).exclude(status__in=_UNSENT)
    slots = {slot.astimezone(UTC) for slot in created.values_list("scheduled_for", flat=True)}
    slots.add(delivery.scheduled_for.astimezone(UTC))
    slots.update(
        slot
        for clock in schedule.times[: delivery.binding.provider_account.daily_quota]
        if (slot := local_slot(local.date(), clock, zone)) is not None
        and slot >= schedule.effective_from
    )
    return local.strftime("%H:%M") if len(slots) > 1 else None
