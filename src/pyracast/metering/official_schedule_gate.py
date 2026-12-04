from datetime import datetime

from django.db import connection
from django.db.models import Q

from pyracast.background.deadlines import DISPATCH_RESERVATION
from pyracast.background.lease import claimable, holding
from pyracast.metering.models import (
    EpiasJobStatus,
    OfficialScheduleDiscoveryJob,
    OfficialScheduleJob,
)

SOURCE_LOCK = 0x4B475550


def provider_available(now: datetime) -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [SOURCE_LOCK])
        if cursor.fetchone() != (True,):
            return False
    for model in (OfficialScheduleJob, OfficialScheduleDiscoveryJob):
        if (
            model.objects.filter(provider_pause_until__gt=now).exists()
            or model.objects.filter(holding(EpiasJobStatus.RUNNING, now)).exists()
        ):
            return False
    return True


def due(now: datetime) -> Q:
    return (
        (Q(status=EpiasJobStatus.PENDING) | claimable(EpiasJobStatus.RUNNING, now))
        & (Q(dispatched_at__isnull=True) | Q(dispatched_at__lte=now - DISPATCH_RESERVATION))
        & Q(available_at__lte=now)
    )
