from dataclasses import dataclass
from datetime import datetime

from pyracast.forecasts.models import CollectionSchedule, CollectionState, UpdateInactiveReason
from pyracast.forecasts.schedule import MAX_UPDATE_TIMES
from pyracast.forecasts.timing import next_forecast_slot
from pyracast.plants.issued_forecasts import last_issued_at
from pyracast.plants.models import Plant
from pyracast.regions.models import RegionStatus


@dataclass(frozen=True, slots=True)
class UpdateTimes:
    enabled: bool
    times: list[str]
    timezone: str
    effective_from: datetime
    state: CollectionState
    inactive_reason: UpdateInactiveReason | None
    last_success_at: datetime | None
    next_collection_at: datetime | None
    max_forecast_times: int


def update_times(schedule: CollectionSchedule, now: datetime) -> UpdateTimes:
    region = schedule.region
    binding = region.approved_binding
    plant_id, enrolled = Plant.objects.forecast_enrollment(region.pk) or (None, False)
    inactive_reason = None
    next_collection_at = None
    if region.status == RegionStatus.PENDING:
        state = CollectionState.WAITING_FOR_APPROVAL
        inactive_reason = UpdateInactiveReason.NOT_APPROVED
    elif (
        region.status != RegionStatus.APPROVED
        or binding is None
        or region.revision != binding.region_revision
    ):
        state = CollectionState.PAUSED
        inactive_reason = UpdateInactiveReason.NOT_APPROVED
    elif schedule.pk is not None and not schedule.enabled:
        state = CollectionState.PAUSED
        inactive_reason = UpdateInactiveReason.SCHEDULE_DISABLED
    elif plant_id is not None and not enrolled:
        state = CollectionState.PAUSED
        inactive_reason = UpdateInactiveReason.NOT_APPROVED
    else:
        state = CollectionState.COLLECTING
        next_collection_at = next_forecast_slot(
            now, region.timezone, schedule.times, schedule.effective_from
        )
    return UpdateTimes(
        enabled=schedule.enabled,
        times=schedule.times,
        timezone=region.timezone,
        effective_from=schedule.effective_from,
        state=state,
        inactive_reason=inactive_reason,
        last_success_at=last_issued_at(plant_id, now) if plant_id is not None else None,
        next_collection_at=next_collection_at,
        max_forecast_times=MAX_UPDATE_TIMES,
    )
