from datetime import UTC, datetime, timedelta

from django.db import connection
from django.db.models import Q

from pyracast.background.deadlines import DISPATCH_RESERVATION
from pyracast.background.lease import claimable, holding
from pyracast.epias import EpiasError
from pyracast.metering.models import (
    EpiasJobStatus,
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.provider_retry import MAX_RETRY_AT, next_retry_at, rate_limit_retry_after

SOURCE_LOCK = 0x4B475550
PLAN_JOB_MODELS = (OfficialScheduleJob, ScheduleDiscoveryJob)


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


def job_retry_at(
    now: datetime, attempts: int, provider_pause_until: datetime | None, *, minimum: timedelta
) -> datetime:
    return max(
        provider_pause_until or now,
        next_retry_at(now, attempts, minimum_seconds=int(minimum.total_seconds())),
    )


def shared_provider_pause_until(now: datetime) -> datetime:
    pauses = (
        model.objects.filter(provider_pause_until__gt=now)
        .order_by("-provider_pause_until")
        .values_list("provider_pause_until", flat=True)
        .first()
        for model in PLAN_JOB_MODELS
    )
    return max((pause for pause in pauses if pause is not None), default=now)


def provider_available(now: datetime) -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [SOURCE_LOCK])
        if cursor.fetchone() != (True,):
            return False
    blocked = Q(provider_pause_until__gt=now) | holding(EpiasJobStatus.RUNNING, now)
    return not any(model.objects.filter(blocked).exists() for model in PLAN_JOB_MODELS)


def due(now: datetime) -> Q:
    return (
        (Q(status=EpiasJobStatus.PENDING) | claimable(EpiasJobStatus.RUNNING, now))
        & (Q(dispatched_at__isnull=True) | Q(dispatched_at__lte=now - DISPATCH_RESERVATION))
        & Q(available_at__lte=now)
    )


def refused_call(error: Exception | None) -> tuple[str, str]:
    if isinstance(error, EpiasError) and error.call is not None:
        return error.call, error.transport or str(error.http_status)
    return "", ""
