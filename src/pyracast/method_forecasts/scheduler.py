import logging
from datetime import datetime
from functools import partial

from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone
from dramatiq import Actor

from pyracast.background.deadlines import PUBLISH_BATCH
from pyracast.background.failures import (
    BACK_OFF,
    Deferrals,
    ItemsFailedError,
    PhaseOutcome,
    isolate,
    publish_after,
)
from pyracast.background.lease import claimable
from pyracast.forecasts.models import (
    CollectionEndpoint,
    CollectionJob,
    CollectionJobStatus,
    CollectionSchedule,
)
from pyracast.forecasts.scheduler import Collecting, collection_gate
from pyracast.forecasts.timing import latest_forecast_slot
from pyracast.plants.models import PlantMethodFacts, active_plant
from pyracast.regions.models import RegionStatus

from .models import MethodSlotJob, SlotStatus

logger = logging.getLogger(__name__)
DEFERRED = Deferrals(BACK_OFF)
WAITING = (SlotStatus.PENDING, SlotStatus.RETRY)
SOLCAST_FIRST = (CollectionJobStatus.PENDING, CollectionJobStatus.RUNNING)


def _schedule(facts: PlantMethodFacts, now: datetime) -> None:
    plant = facts.plant
    region = plant.region
    gate = collection_gate(region, CollectionSchedule.objects.filter(region=region).first())
    if not isinstance(gate, Collecting):
        return
    timing = gate.timing
    slot = latest_forecast_slot(
        now, region.timezone, timing.times, max(facts.recorded_at, timing.effective_from)
    )
    if slot is None:
        return
    MethodSlotJob.objects.filter(plant=plant, slot_at__lt=slot).filter(
        Q(status__in=WAITING) | claimable(SlotStatus.RUNNING, now)
    ).update(
        status=SlotStatus.STALE,
        last_error="superseded",
        finished_at=now,
        lease_token=None,
        lease_expires_at=None,
    )
    MethodSlotJob.objects.get_or_create(plant=plant, slot_at=slot, defaults={"available_at": now})


def _schedule_enrolled(now: datetime) -> None:
    enrolled = (
        PlantMethodFacts.objects.filter(active_plant("plant__"))
        .exclude(plant_id__in=DEFERRED.active(now))
        .select_related("plant__region__approved_binding")
        .order_by("plant_id", "recorded_at", "pk")
        .distinct("plant_id")
    )
    isolate(
        enrolled.iterator(),
        partial(_schedule, now=now),
        logger=logger,
        event="method_plant_failed",
        name=lambda facts: str(facts.plant_id),
        back_off=lambda facts: DEFERRED.defer(facts.plant_id, now),
    )


def due_slot_jobs(now: datetime) -> QuerySet[MethodSlotJob]:
    return (
        MethodSlotJob.objects.filter(
            active_plant("plant__"),
            available_at__lte=now,
            plant__region__status=RegionStatus.APPROVED,
        )
        .exclude(plant__region__collectionschedule__enabled=False)
        .filter(Q(status__in=WAITING) | claimable(SlotStatus.RUNNING, now))
    )


def _pending(now: datetime) -> list[int]:
    solcast = CollectionJob.objects.filter(
        binding_id=OuterRef("plant__region__approved_binding_id"),
        endpoint=CollectionEndpoint.FORECASTS,
        scheduled_for=OuterRef("slot_at"),
        status__in=SOLCAST_FIRST,
    )
    return list(
        due_slot_jobs(now)
        .filter(~Exists(solcast))
        .order_by("available_at", "pk")
        .values_list("pk", flat=True)[:PUBLISH_BATCH]
    )


def dispatch_method_issues(actor: Actor[[int], None]) -> PhaseOutcome:
    now = timezone.now()
    try:
        published = publish_after(
            partial(_schedule_enrolled, now),
            partial(_pending, now),
            actor,
            logger=logger,
            phase="method",
        )
    except ItemsFailedError as error:
        return PhaseOutcome(error.published, f"method_plants_failed:{error.count}")
    return PhaseOutcome(published)
