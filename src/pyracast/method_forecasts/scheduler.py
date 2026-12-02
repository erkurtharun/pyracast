import logging
from datetime import datetime
from functools import partial

from django.db.models import Exists, OuterRef, Q, QuerySet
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
from pyracast.background.lease import claimable, holding
from pyracast.forecasts.jobs.ready import slot_bound_jobs
from pyracast.forecasts.timing import update_start
from pyracast.plants.models import PlantMethodFacts, active_plant
from pyracast.regions.models import approved_at_current_revision
from pyracast.update_clock import (
    MORNING_UTC,
    QUALIFIED_ZONES,
    catch_up_checks,
    morning_of,
    window_checks,
)

from .models import MethodSlotJob, SlotPhase, SlotStatus

logger = logging.getLogger(__name__)
DEFERRED = Deferrals(BACK_OFF)
WAITING = (SlotStatus.PENDING, SlotStatus.RETRY)


def _schedule(facts: PlantMethodFacts, now: datetime) -> None:
    plant = facts.plant
    start = update_start(plant.region)
    reference = morning_of(now)
    if (
        start is None
        or reference < max(facts.recorded_at, start)
        or now > catch_up_checks(reference)[-1]
    ):
        return
    MethodSlotJob.objects.filter(
        plant=plant, slot_at__lt=reference, slot_at__time=MORNING_UTC.replace(tzinfo=None)
    ).filter(Q(status__in=WAITING) | claimable(SlotStatus.RUNNING, now)).update(
        status=SlotStatus.STALE,
        last_error="superseded",
        finished_at=now,
        lease_token=None,
        lease_expires_at=None,
        check_retry=None,
    )
    MethodSlotJob.objects.get_or_create(
        plant=plant, slot_at=reference, defaults={"available_at": window_checks(reference)[0]}
    )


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


def issuable() -> Q:
    return (
        active_plant("plant__")
        & approved_at_current_revision("plant__region__")
        & Q(plant__region__timezone__in=QUALIFIED_ZONES)
    )


def due_slot_jobs(now: datetime) -> QuerySet[MethodSlotJob]:
    return MethodSlotJob.objects.filter(
        issuable(),
        Q(status__in=WAITING) | claimable(SlotStatus.RUNNING, now),
        available_at__lte=now,
    )


def awaiting_method_issue(now: datetime) -> Q:
    reference = morning_of(now)
    if now >= catch_up_checks(reference)[0]:
        return Q(pk__in=[])
    last = window_checks(reference)[-1]
    unfinished = MethodSlotJob.objects.filter(
        issuable(),
        Q(status=SlotStatus.PENDING)
        | Q(status=SlotStatus.RETRY, available_at__lte=last)
        | holding(SlotStatus.RUNNING, now),
        plant__region_id=OuterRef("binding__region_id"),
        plant__region__approved_binding_id=OuterRef("binding_id"),
        slot_at=reference,
        phase=SlotPhase.WINDOW,
    )
    return slot_bound_jobs() & Q(Exists(unfinished), scheduled_for__range=(reference, last))


def _pending(now: datetime) -> list[int]:
    return list(
        due_slot_jobs(now)
        .order_by("available_at", "pk")
        .values_list("pk", flat=True)[:PUBLISH_BATCH]
    )


def dispatch_method_issues(actor: Actor[[int], None], now: datetime) -> PhaseOutcome:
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
