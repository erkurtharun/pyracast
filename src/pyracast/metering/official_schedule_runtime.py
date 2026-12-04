import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from uuid import UUID

from django.db import transaction
from django.db.models import Case, F, When
from django.utils import timezone
from dramatiq import Actor

from pyracast.background.actor import fresh_connections
from pyracast.background.claims import claim_unless_contended
from pyracast.background.clock import Clock
from pyracast.background.deadlines import ACTORS, LAST_REQUEST_START
from pyracast.background.failures import BACK_OFF, log_failure, publish_after
from pyracast.background.lease import owns, release, take
from pyracast.background.retry_policy import PROVIDER_JOB
from pyracast.epias import CREDENTIALS_MISSING, EpiasCredentialsError, EpiasError
from pyracast.metering.models import (
    EpiasJobError,
    EpiasJobStatus,
    OfficialScheduleDiscoveryError,
    OfficialScheduleJob,
    OfficialScheduleSnapshot,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_gate import (
    due,
    job_retry_at,
    provider_available,
    provider_cooldown,
)
from pyracast.metering.official_schedule_precedence import preferred_schedule_mappings
from pyracast.metering.official_schedule_scheduler import (
    eligible_collection_mappings,
    enqueue_official_schedule_jobs,
)
from pyracast.metering.official_schedules import collect_official_schedule

ACTOR = "collect_first_kgup"
PUBLICATION_RETRY = timedelta(minutes=30)
FINAL_RETRY_MARGIN = timedelta(minutes=1)
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class JobLease:
    job: OfficialScheduleJob
    token: UUID


def _available(job: OfficialScheduleJob) -> bool:
    mapping = preferred_schedule_mappings(eligible_collection_mappings(), job.target_date).filter(
        pk=job.mapping_id
    )
    if job.retry_until is not None:
        mapping = mapping.exclude(
            connection_revision__official_schedule_discovery__last_error=(
                OfficialScheduleDiscoveryError.MAPPING_CHANGED
            )
        )
    return mapping.exists()


def _stored(job: OfficialScheduleJob) -> bool:
    snapshots = OfficialScheduleSnapshot.objects.filter(
        mapping_id=job.mapping_id, target_date=job.target_date
    )
    if job.recheck_requested_at is not None:
        snapshots = snapshots.filter(retrieved_at__gte=job.recheck_requested_at)
    return snapshots.exists()


def _save_outcome(
    job: OfficialScheduleJob,
    status: EpiasJobStatus,
    error: EpiasJobError | str,
) -> None:
    release(job)
    job.status = status
    job.last_error = error
    job.save()


@transaction.atomic
def claim_official_schedule(job_id: int, now: datetime) -> JobLease | None:
    if not provider_available(now):
        return None
    job = (
        OfficialScheduleJob.objects.select_for_update(of=("self",))
        .select_related("mapping")
        .filter(pk=job_id)
        .first()
    )
    if (
        job is None
        or job.status not in (EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING)
        or job.available_at > now
    ):
        return None
    if not _available(job):
        _save_outcome(job, EpiasJobStatus.SUPERSEDED, "")
        return None
    if _stored(job):
        _save_outcome(job, EpiasJobStatus.SUCCEEDED, "")
        return None
    if job.retry_until is not None and job.retry_until <= now:
        job.retry_until = None
        job.attempts = 0
    if job.retry_until is None and PROVIDER_JOB.exhausted(job.attempts):
        _save_outcome(job, EpiasJobStatus.FAILED, EpiasJobError.ATTEMPTS_EXHAUSTED)
        return None
    token = take(job, EpiasJobStatus.RUNNING, now, ACTORS[ACTOR].lease)
    job.save()
    return JobLease(job, token)


def _lease_row(lease: JobLease, now: datetime) -> OfficialScheduleJob | None:
    job = (
        OfficialScheduleJob.objects.select_for_update(of=("self",))
        .select_related("mapping")
        .filter(pk=lease.job.pk)
        .first()
    )
    if job is not None and owns(job, lease.token, EpiasJobStatus.RUNNING, now):
        return job
    return None


def _may_publish(lease: JobLease, now: datetime) -> bool:
    return _lease_row(lease, now) is not None


def _collection_retry_at(
    job: OfficialScheduleJob, now: datetime, next_at: datetime, *, rate_limited: bool
) -> datetime | None:
    if job.retry_until is None:
        return None if PROVIDER_JOB.exhausted(job.attempts) else next_at
    last_start = job.retry_until - FINAL_RETRY_MARGIN
    if (
        not rate_limited
        and now < last_start < next_at
        and (job.provider_pause_until or now) <= last_start
    ):
        return last_start
    return next_at


@transaction.atomic
def _finish(lease: JobLease, now: datetime, error: Exception | None, *, collected: bool) -> bool:
    job = _lease_row(lease, now)
    if job is None:
        return False
    job.provider_pause_until, rate_limited = provider_cooldown(now, error)
    job.attempts -= int(rate_limited)
    if not _available(job) or (
        isinstance(error, EpiasError) and str(error) == "epias_schedule_mapping_unavailable"
    ):
        reason = ""
        if rate_limited:
            job.available_at = job_retry_at(
                now, job.attempts, job.provider_pause_until, minimum=PUBLICATION_RETRY
            )
            reason = EpiasJobError.PROVIDER_FAILURE
        _save_outcome(job, EpiasJobStatus.SUPERSEDED, reason)
        return False
    if collected or _stored(job):
        _save_outcome(job, EpiasJobStatus.SUCCEEDED, "")
        return True
    retryable = not isinstance(error, EpiasError) or error.retryable
    if isinstance(error, EpiasCredentialsError):
        job.attempts -= 1
        reason = (
            EpiasJobError.CREDENTIALS_MISSING
            if str(error) == CREDENTIALS_MISSING
            else EpiasJobError.CREDENTIALS_REJECTED
        )
        next_at = now + BACK_OFF
        job.provider_pause_until = next_at
        retryable = True
    else:
        reason = EpiasJobError.PROVIDER_FAILURE
        if error is None:
            reason = EpiasJobError.UNPUBLISHED_DATA
        elif isinstance(error, EpiasError) and str(error) == "epias_official_schedule_partial":
            reason = EpiasJobError.PARTIAL_DATA
        elif (
            isinstance(error, EpiasError)
            and not error.retryable
            and str(error) == "epias_schedule_identity_mismatch"
            and job.retry_until is not None
            and job.mapping.connection_revision_id is not None
        ):
            ScheduleDiscoveryJob.objects.update_or_create(
                connection_revision_id=job.mapping.connection_revision_id,
                defaults={
                    "status": EpiasJobStatus.FAILED,
                    "available_at": now,
                    "last_error": OfficialScheduleDiscoveryError.MAPPING_CHANGED,
                    "lease_token": None,
                    "lease_expires_at": None,
                },
            )
        next_at = job_retry_at(
            now, job.attempts, job.provider_pause_until, minimum=PUBLICATION_RETRY
        )
    retry_at = (
        _collection_retry_at(job, now, next_at, rate_limited=rate_limited) if retryable else None
    )
    if retry_at is not None:
        job.available_at = retry_at
        job.dispatched_at = None
        _save_outcome(job, EpiasJobStatus.PENDING, reason)
    elif reason in (EpiasJobError.UNPUBLISHED_DATA, EpiasJobError.PARTIAL_DATA):
        _save_outcome(job, EpiasJobStatus.AWAITING_PUBLICATION, reason)
    else:
        _save_outcome(job, EpiasJobStatus.FAILED, reason)
    return False


def run_official_schedule_job(job_id: int, *, now: datetime | None = None) -> bool:
    clock = Clock(now or timezone.now())
    lease = claim_unless_contended(
        ACTOR, job_id, lambda: claim_official_schedule(job_id, clock.now())
    )
    if lease is None:
        return False
    error = None
    collected = False
    try:
        collected = (
            collect_official_schedule(
                lease.job.mapping_id,
                lease.job.target_date,
                deadline=clock.started + LAST_REQUEST_START.total_seconds(),
                may_publish=lambda: _may_publish(lease, clock.now()),
            )
            is not None
        )
    except Exception as failed:
        error = failed
        log_failure(logger, "official_schedule_fetch_failed", failed, job=job_id)
    return _finish(lease, clock.now(), error, collected=collected)


@fresh_connections
def deliver_official_schedule(job_id: int) -> None:
    run_official_schedule_job(job_id)


@transaction.atomic
def reserve_official_schedule_jobs(now: datetime) -> list[int]:
    if not provider_available(now):
        return []
    candidates = OfficialScheduleJob.objects.filter(due(now))
    if ScheduleDiscoveryJob.objects.filter(due(now)).exists():
        candidates = candidates.filter(retry_until__gt=now)
    ids = list(
        candidates.select_for_update(skip_locked=True)
        .alias(
            daily_deadline=Case(When(retry_until__gt=now, then="retry_until")),
            closing_at=Case(
                When(
                    retry_until__gt=now,
                    retry_until__lte=now + PUBLICATION_RETRY,
                    then="retry_until",
                )
            ),
        )
        .order_by(
            F("closing_at").asc(nulls_last=True),
            F("daily_deadline").desc(nulls_last=True),
            "available_at",
            "pk",
        )
        .values_list("pk", flat=True)[:1]
    )
    OfficialScheduleJob.objects.filter(pk__in=ids).update(dispatched_at=now)
    return ids


def dispatch_official_schedule(actor: Actor[[int], None], *, now: datetime) -> int:
    return publish_after(
        partial(enqueue_official_schedule_jobs, now),
        partial(reserve_official_schedule_jobs, now),
        actor,
        logger=logger,
        phase="official_schedule",
    )
