from datetime import datetime

from django.db.models import Q

from pyracast.background.deadlines import DISPATCH_RESERVATION
from pyracast.background.lease import holding

from .models import RetrospectiveUnit, UnitStatus
from .retrospective_throttle import live_priority


def unit_in_flight(now: datetime, *, exclude_unit_id: int | None = None) -> bool:
    units = RetrospectiveUnit.objects.filter(
        holding(UnitStatus.RUNNING, now) | Q(dispatched_at__gt=now - DISPATCH_RESERVATION)
    )
    if exclude_unit_id is not None:
        units = units.exclude(pk=exclude_unit_id)
    return units.exists()


def quiet(now: datetime) -> bool:
    return not unit_in_flight(now) and not live_priority(now)
