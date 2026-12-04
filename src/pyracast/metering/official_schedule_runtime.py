import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from uuid import UUID

from django.db import transaction
from django.db.models import F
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
    OfficialScheduleDiscoveryJob,
    OfficialScheduleJob,
    OfficialScheduleSnapshot,
)
from pyracast.metering.official_schedule_gate import due, provider_available
from pyracast.metering.official_schedule_scheduler import (
    covers_day,
    eligible_collection_mappings,
    enqueue_official_schedule_jobs,
)
from pyracast.metering.official_schedules import collect_official_schedule
from pyracast.provider_retry import next_retry_at

ACTOR = "collect_first_kgup"
PUBLICATION_RETRY = timedelta(minutes=30)
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class JobLease:
    job: OfficialScheduleJob
    token: UUID


def _available(job: OfficialScheduleJob) -> bool:
    mapping = eligible_collection_mappings().filter(pk=job.mapping_id)
    if job.retry_until is not None:
        mapping = mapping.exclude(
            connection_revision__official_schedule_discovery__last_error=(
                OfficialScheduleDiscoveryError.MAPPING_CHANGED
            )
        )
    return mapping.exists() and covers_day(job.mapping, job.target_date)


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
    elif _stored(job):
        _save_outcome(job, EpiasJobStatus.SUCCEEDED, "")
    elif job.retry_until is not None and job.retry_until <= now:
        status = (
            EpiasJobStatus.AWAITING_PUBLICATION
            if job.last_error in (EpiasJobError.UNPUBLISHED_DATA, EpiasJobError.PARTIAL_DATA)
            else EpiasJobStatus.FAILED
        )
        _save_outcome(job, status, job.last_error or EpiasJobError.RETRY_WINDOW_EXPIRED)
    elif job.retry_until is None and PROVIDER_JOB.exhausted(job.attempts):
        _save_outcome(job, EpiasJobStatus.FAILED, EpiasJobError.ATTEMPTS_EXHAUSTED)
    else:
        token = take(job, EpiasJobStatus.RUNNING, now, ACTORS[ACTOR].lease)
        job.save()
        return JobLease(job, token)
    return None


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


@transaction.atomic
def _finish(lease: JobLease, now: datetime, error: Exception | None, *, collected: bool) -> bool:
    job = _lease_row(lease, now)
    if job is None:
        return False
    if not _available(job) or (
        isinstance(error, EpiasError) and str(error) == "epias_schedule_mapping_unavailable"
    ):
        _save_outcome(job, EpiasJobStatus.SUPERSEDED, "")
        return False
    if collected or _stored(job):
        _save_outcome(job, EpiasJobStatus.SUCCEEDED, "")
        return True
    retryable = not isinstance(error, EpiasError) or error.retryable
    delay = error.retry_after_seconds if isinstance(error, EpiasError) else None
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
            OfficialScheduleDiscoveryJob.objects.update_or_create(
                connection_revision_id=job.mapping.connection_revision_id,
                defaults={
                    "status": EpiasJobStatus.FAILED,
                    "available_at": now,
                    "last_error": OfficialScheduleDiscoveryError.MAPPING_CHANGED,
                    "lease_token": None,
                    "lease_expires_at": None,
                },
            )
        next_at = next_retry_at(
            now, job.attempts, delay, minimum_seconds=int(PUBLICATION_RETRY.total_seconds())
        )
        if delay is not None:
            job.provider_pause_until = next_at
    exhausted = (
        next_at >= job.retry_until
        if job.retry_until is not None
        else PROVIDER_JOB.exhausted(job.attempts)
    )
    if retryable and not exhausted:
        job.available_at = next_at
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
    if OfficialScheduleDiscoveryJob.objects.filter(due(now)).exists():
        candidates = candidates.filter(retry_until__isnull=False)
    ids = list(
        candidates.select_for_update(skip_locked=True)
        .order_by(F("retry_until").desc(nulls_last=True), "available_at", "pk")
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
