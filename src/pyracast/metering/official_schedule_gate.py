from datetime import UTC, datetime, timedelta

from django.db import connection
from django.db.models import Q

from pyracast.background.deadlines import DISPATCH_RESERVATION
from pyracast.background.lease import claimable, holding
from pyracast.epias import EpiasError
from pyracast.metering.models import (
    EpiasJobStatus,
    OfficialScheduleDiscoveryJob,
    OfficialScheduleJob,
)
from pyracast.provider_retry import MAX_RETRY_AT, rate_limit_retry_after

SOURCE_LOCK = 0x4B475550
RATE_LIMIT_RECOVERY = timedelta(days=1)


def provider_cooldown(now: datetime, error: Exception | None) -> tuple[datetime | None, bool]:
    if not isinstance(error, EpiasError):
        return None, False
    rate_limited = error.http_status == 429
    delay = (
        rate_limit_retry_after(error.retry_after_seconds)
        if rate_limited
        else error.retry_after_seconds
    )
    if delay is None:
        return None, False
    start = min(now.astimezone(UTC), MAX_RETRY_AT)
    return start + min(timedelta(seconds=delay), MAX_RETRY_AT - start), rate_limited


def provider_window(now: datetime) -> tuple[bool, datetime | None]:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [SOURCE_LOCK])
        if cursor.fetchone() != (True,):
            return False, None
    models = (OfficialScheduleJob, OfficialScheduleDiscoveryJob)
    paused_until = max(
        (
            pause
            for model in models
            if (
                pause := model.objects.filter(provider_pause_until__gt=now)
                .order_by("-provider_pause_until")
                .values_list("provider_pause_until", flat=True)
                .first()
            )
            is not None
        ),
        default=None,
    )
    if paused_until is not None:
        return False, paused_until
    busy = any(
        model.objects.filter(holding(EpiasJobStatus.RUNNING, now)).exists() for model in models
    )
    return not busy, None


def provider_available(now: datetime) -> bool:
    return provider_window(now)[0]


def due(now: datetime) -> Q:
    return (
        (Q(status=EpiasJobStatus.PENDING) | claimable(EpiasJobStatus.RUNNING, now))
        & (Q(dispatched_at__isnull=True) | Q(dispatched_at__lte=now - DISPATCH_RESERVATION))
        & Q(available_at__lte=now)
    )
