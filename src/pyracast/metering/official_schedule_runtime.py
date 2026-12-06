import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from uuid import UUID

from django.db import transaction
from django.db.models import Case, Exists, F, OuterRef, Q, QuerySet, When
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
    PUBLICATION_GAPS,
    automatic_return_at,
    automatic_return_window_open,
    days_begun,
    eligible_collection_mappings,
    enqueue_official_schedule_jobs,
    jobs_blocked_by_mapping_change,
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


def _is_returning(job: OfficialScheduleJob) -> bool:
    return job.automatic_returns > 0 and job.recheck_requested_at is None


def _available(job: OfficialScheduleJob) -> bool:
    mappings = preferred_schedule_mappings(eligible_collection_mappings(), job.target_date)
    return (
        OfficialScheduleJob.objects.filter(pk=job.pk, mapping__in=mappings)
        .exclude(jobs_blocked_by_mapping_change(Q(retry_until__isnull=False)))
        .exists()
    )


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


def _ending_status(reason: str) -> EpiasJobStatus:
    return (
        EpiasJobStatus.AWAITING_PUBLICATION if reason in PUBLICATION_GAPS else EpiasJobStatus.FAILED
    )


def _settle_or_return(job: OfficialScheduleJob, now: datetime, reason: str) -> None:
    next_at = automatic_return_at(job, now, reason)
    if next_at is None:
        _save_outcome(job, _ending_status(reason), reason)
        return
    job.automatic_returns += 1
    job.attempts = PROVIDER_JOB.max_attempts - 1
    job.available_at = next_at
    job.dispatched_at = None
    _save_outcome(job, EpiasJobStatus.PENDING, reason)


def _daily_retry_until(job: OfficialScheduleJob) -> datetime | None:
    return None if _is_returning(job) else job.retry_until


@transaction.atomic
def claim_official_schedule(job_id: int, now: datetime) -> JobLease | None:
    if not provider_available(now):
        return None
    job = (
        OfficialScheduleJob.objects.select_for_update(of=("self",))
        .select_related("mapping")
        .filter(days_begun(now), pk=job_id)
        .first()
    )
    if (
        job is None
        or job.status not in (EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING)
        or job.available_at > now
    ):
        return None
    if not _available(job):
        _save_outcome(job, EpiasJobStatus.SUPERSEDED, job.last_error if _is_returning(job) else "")
        return None
    if _stored(job):
        _save_outcome(job, EpiasJobStatus.SUCCEEDED, "")
        return None
    if job.retry_until is not None and job.retry_until <= now:
        job.retry_until = None
        if not _is_returning(job):
            job.attempts = 0
    if (
        _is_returning(job)
        and job.last_error
        and not automatic_return_window_open(job, now, job.last_error)
    ):
        _save_outcome(job, _ending_status(job.last_error), job.last_error)
        return None
    if _daily_retry_until(job) is None and PROVIDER_JOB.exhausted(job.attempts):
        reason = job.last_error if _is_returning(job) else ""
        _settle_or_return(job, now, reason or EpiasJobError.ATTEMPTS_EXHAUSTED)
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
    deadline = _daily_retry_until(job)
    if deadline is None:
        return None if PROVIDER_JOB.exhausted(job.attempts) else next_at
    last_start = deadline - FINAL_RETRY_MARGIN
    if (
        not rate_limited
        and now < last_start < next_at
        and (job.provider_pause_until or now) <= last_start
    ):
        return last_start
    return next_at


def _pending_reason(job: OfficialScheduleJob, now: datetime, reason: EpiasJobError) -> str:
    if _is_returning(job) and (
        job.last_error in PUBLICATION_GAPS
        or (reason in PUBLICATION_GAPS and not automatic_return_window_open(job, now, reason))
    ):
        return job.last_error
    return reason


def _failed_call(error: Exception | None) -> tuple[str, str]:
    if isinstance(error, EpiasError) and error.call is not None:
        return error.call, error.transport or str(error.http_status)
    return "", ""


@transaction.atomic
def _finish(lease: JobLease, now: datetime, error: Exception | None, *, collected: bool) -> bool:
    job = _lease_row(lease, now)
    if job is None:
        return False
    job.last_call, job.last_call_status = _failed_call(error)
    job.provider_pause_until, rate_limited = provider_cooldown(now, error)
    job.attempts -= int(rate_limited)
    if not _available(job) or (
        isinstance(error, EpiasError) and str(error) == "epias_schedule_mapping_unavailable"
    ):
        superseded_reason = ""
        if rate_limited:
            job.available_at = job_retry_at(
                now, job.attempts, job.provider_pause_until, minimum=PUBLICATION_RETRY
            )
            superseded_reason = EpiasJobError.PROVIDER_FAILURE
        _save_outcome(
            job,
            EpiasJobStatus.SUPERSEDED,
            job.last_error if _is_returning(job) else superseded_reason,
        )
        return False
    if collected or _stored(job):
        job.last_call = job.last_call_status = ""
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
        _save_outcome(job, EpiasJobStatus.PENDING, _pending_reason(job, now, reason))
    else:
        _settle_or_return(job, now, reason)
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
        call, status = _failed_call(failed)
        log_failure(
            logger,
            "official_schedule_fetch_failed",
            failed,
            job=job_id,
            call=call or "-",
            status=status or "-",
        )
    return _finish(lease, clock.now(), error, collected=collected)


@fresh_connections
def deliver_official_schedule(job_id: int) -> None:
    run_official_schedule_job(job_id)


def due_official_collections(now: datetime) -> QuerySet[OfficialScheduleJob]:
    candidates = OfficialScheduleJob.objects.filter(due(now), days_begun(now))
    if ScheduleDiscoveryJob.objects.filter(due(now)).exists():
        candidates = candidates.filter(retry_until__gt=now)
    return candidates


def actionable_official_collection(now: datetime) -> bool:
    mappings = preferred_schedule_mappings(eligible_collection_mappings(), OuterRef("target_date"))
    archived = OfficialScheduleSnapshot.objects.filter(
        mapping_id=OuterRef("mapping_id"), target_date=OuterRef("target_date")
    )
    due_jobs = (
        due_official_collections(now)
        .filter(Exists(mappings.filter(pk=OuterRef("mapping_id"))))
        .exclude(jobs_blocked_by_mapping_change(Q(retry_until__isnull=False)))
    )
    return due_jobs.exclude(
        Q(recheck_requested_at__isnull=True) & Exists(archived)
        | Q(recheck_requested_at__isnull=False)
        & Exists(archived.filter(retrieved_at__gte=OuterRef("recheck_requested_at")))
    ).exists()


@transaction.atomic
def reserve_official_schedule_jobs(now: datetime) -> list[int]:
    if not provider_available(now):
        return []
    candidates = due_official_collections(now)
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
