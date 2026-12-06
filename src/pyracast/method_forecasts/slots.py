from datetime import datetime

from django.db.models import Q, QuerySet

from pyracast.background.lease import claimable, holding
from pyracast.plants.models import active_plant
from pyracast.regions.models import approved_at_current_revision
from pyracast.update_clock import QUALIFIED_ZONES

from .models import MethodSlotJob, SlotStatus

WAITING = (SlotStatus.PENDING, SlotStatus.RETRY)


def issuable() -> Q:
    return (
        active_plant("plant__")
        & approved_at_current_revision("plant__region__")
        & Q(plant__region__timezone__in=QUALIFIED_ZONES)
    )


def claimable_slots(now: datetime) -> QuerySet[MethodSlotJob]:
    return MethodSlotJob.objects.filter(
        Q(status__in=WAITING) | claimable(SlotStatus.RUNNING, now),
        available_at__lte=now,
    )


def due_slot_jobs(now: datetime) -> QuerySet[MethodSlotJob]:
    return claimable_slots(now).filter(issuable())


def method_slot_open(now: datetime, lookahead: datetime) -> bool:
    return MethodSlotJob.objects.filter(
        holding(SlotStatus.RUNNING, now)
        | Q(pk__in=due_slot_jobs(now).values("pk"))
        | Q(pk__in=due_slot_jobs(lookahead).values("pk"))
    ).exists()
