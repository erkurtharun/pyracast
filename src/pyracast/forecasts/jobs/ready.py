from datetime import datetime

from django.db.models import Q, QuerySet

from pyracast.background.lease import claimable
from pyracast.forecasts.models import CollectionJob, CollectionJobError, CollectionJobStatus
from pyracast.regions.models import active_region

WAITING = (CollectionJobStatus.PENDING, CollectionJobStatus.RETRY)


def cleared_cooldown() -> Q:
    """A throttled retry whose account delay was cleared: it is ready before its available_at."""
    return Q(
        status=CollectionJobStatus.RETRY,
        last_error=CollectionJobError.PROVIDER_THROTTLED,
        binding__provider_account__request_blocked_until__isnull=True,
    )


def ready_jobs(now: datetime) -> QuerySet[CollectionJob]:
    return CollectionJob.objects.filter(
        active_region("binding__region__"),
        Q(available_at__lte=now) | cleared_cooldown(),
        Q(status__in=WAITING) | claimable(CollectionJobStatus.RUNNING, now),
    )


def pending_job_ids(now: datetime, limit: int = 100) -> list[int]:
    return list(ready_jobs(now).order_by("available_at", "pk").values_list("pk", flat=True)[:limit])
