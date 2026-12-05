from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from pyracast.epias import TIMEZONE
from pyracast.metering.models import (
    EpiasJobError,
    EpiasJobStatus,
    OfficialScheduleJob,
    OfficialScheduleSnapshot,
)
from pyracast.metering.official_schedule_runtime import (
    reserve_official_schedule_jobs,
    run_official_schedule_job,
)
from pyracast.metering.official_schedule_scheduler import (
    DAY,
    enqueue_official_schedule_jobs,
    queue_official_schedule_backfill,
)
from pyracast.plants.models import Plant
from tests.support.domain import NOW, System
from tests.support.official_schedule import automatic_mapping, stored_snapshot
from tests.support.official_schedule_jobs import (
    EVENING,
    MIDNIGHT,
    TODAY,
    UNIT,
    JobProvider,
    manual_mapping,
    refused,
)
from tests.support.official_schedule_jobs import setup as setup
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)
DELIVERY_DAY = TODAY + DAY
DAILY_DEADLINE = MIDNIGHT + timedelta(days=1, hours=9)


def _run_for_day(
    monkeypatch: pytest.MonkeyPatch, provider: JobProvider, job: OfficialScheduleJob, now: datetime
) -> bool:
    monkeypatch.setattr(timezone, "now", lambda: now)
    provider.retrieved_at = now
    provider.calls.clear()
    succeeded = run_official_schedule_job(job.pk, now=now)
    assert provider.calls
    assert {day for _, day in provider.calls} == {job.target_date}
    assert job.target_date <= now.astimezone(TIMEZONE).date()
    job.refresh_from_db()
    return succeeded


def _assert_return(job: OfficialScheduleJob, count: int, now: datetime, hours: int) -> None:
    assert (job.status, job.automatic_returns) == (EpiasJobStatus.PENDING, count)
    earliest = now + timedelta(hours=hours)
    assert earliest <= job.available_at <= earliest + timedelta(seconds=31)


@pytest.mark.parametrize("automatic", [False, True], ids=["manual", "automatic"])
def test_the_daily_job_starts_at_its_istanbul_midnight(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch, automatic: bool
) -> None:
    system, plant, provider = setup
    first = TODAY if automatic else TODAY - 6 * DAY
    mapping = (
        automatic_mapping(system, plant, first, NOW, unit=UNIT)
        if automatic
        else manual_mapping(system, plant)
    )
    for offset in range((TODAY - first).days):
        stored_snapshot(mapping, first + offset * DAY, NOW)
    jobs = OfficialScheduleJob.objects.filter(mapping=mapping)

    for now in (NOW, EVENING):
        enqueue_official_schedule_jobs(now)
        assert list(jobs.values_list("target_date", flat=True)) == [TODAY]
    enqueue_official_schedule_jobs(MIDNIGHT.astimezone(UTC))
    job = jobs.get(target_date=DELIVERY_DAY)
    assert (job.available_at, job.retry_until, job.automatic_returns) == (
        MIDNIGHT,
        DAILY_DEADLINE,
        0,
    )
    assert jobs.get(target_date=TODAY).status == EpiasJobStatus.PENDING
    assert reserve_official_schedule_jobs(MIDNIGHT.astimezone(UTC)) == [job.pk]
    assert _run_for_day(monkeypatch, provider, job, MIDNIGHT.astimezone(UTC))
    assert [call for call, _ in provider.calls] == (
        ["plant_list", "units_by_plant", "organization_list", "unit_check", "plan"]
        if automatic
        else ["units_by_org", "plan"]
    )
    assert (job.status, job.attempts) == (EpiasJobStatus.SUCCEEDED, 1)
    assert OfficialScheduleSnapshot.objects.filter(
        mapping=mapping, target_date=DELIVERY_DAY
    ).exists()


def test_midnight_creates_each_plants_job_and_reserves_one_per_cycle(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _ = setup
    first = automatic_mapping(system, plant, DELIVERY_DAY, NOW)
    second = automatic_mapping(
        system,
        sibling_plant(system),
        DELIVERY_DAY,
        NOW,
        provider_plant_id=789,
        plant_eic="40W000000000789C",
        unit=UNIT,
    )
    enqueue_official_schedule_jobs(MIDNIGHT.astimezone(UTC))
    jobs = dict(
        OfficialScheduleJob.objects.filter(target_date=DELIVERY_DAY).values_list("mapping_id", "pk")
    )
    assert set(jobs) == {first.pk, second.pk}
    first_reservation = reserve_official_schedule_jobs(MIDNIGHT)
    second_reservation = reserve_official_schedule_jobs(MIDNIGHT)
    assert len(first_reservation) == len(second_reservation) == 1
    assert first_reservation[0] != second_reservation[0]
    assert {first_reservation[0], second_reservation[0]} == {jobs[first.pk], jobs[second.pk]}


@pytest.mark.parametrize(
    ("shape", "refuses"),
    [
        ("ladder", False),
        ("ladder", True),
        ("returning", False),
        ("returning", True),
        ("expired-lease", False),
        ("late-return", True),
    ],
)
def test_an_existing_future_job_waits_and_then_keeps_its_attempt_budget(
    setup: tuple[System, Plant, JobProvider],
    monkeypatch: pytest.MonkeyPatch,
    shape: str,
    refuses: bool,
) -> None:
    system, plant, provider = setup
    mapping = automatic_mapping(system, plant, DELIVERY_DAY, NOW, unit=UNIT)
    late = MIDNIGHT + timedelta(hours=23, minutes=6)
    available, attempts, returns, status, reason = {
        "ladder": (NOW + timedelta(minutes=30), 1, 0, "pending", "unpublished_data"),
        "returning": (late - DAY, 2, 2, "pending", "epias_provider_failure"),
        "expired-lease": (NOW, 1, 0, "running", ""),
        "late-return": (late, 2, 3, "pending", "epias_provider_failure"),
    }[shape]
    jobs = OfficialScheduleJob.objects.filter(mapping=mapping, target_date=DELIVERY_DAY)
    job = jobs.create(
        mapping=mapping,
        target_date=DELIVERY_DAY,
        available_at=available,
        retry_until=DAILY_DEADLINE,
        status=status,
        attempts=attempts,
        automatic_returns=returns,
        last_error=reason,
        dispatched_at=NOW,
        lease_token=uuid4() if status == "running" else None,
        lease_expires_at=NOW + timedelta(minutes=1) if status == "running" else None,
    )
    before = jobs.values().get()
    monkeypatch.setattr(timezone, "now", lambda: EVENING)
    reserved = reserve_official_schedule_jobs(EVENING)
    ran = run_official_schedule_job(job.pk, now=EVENING)
    assert (reserved, ran, jobs.values().get(), provider.calls) == ([], False, before, [])

    enqueue_official_schedule_jobs(MIDNIGHT)
    assert jobs.values().get() == before
    due = MIDNIGHT if shape != "late-return" else late
    if due == late:
        assert reserve_official_schedule_jobs(MIDNIGHT) == []
    assert reserve_official_schedule_jobs(due) == [job.pk]
    if refuses:
        provider.refusals["plan"] = refused("plan", 400)
    assert _run_for_day(monkeypatch, provider, job, due) is (not refuses)
    assert job.retry_until == DAILY_DEADLINE
    if not refuses:
        assert (job.status, job.attempts, job.automatic_returns) == (
            EpiasJobStatus.SUCCEEDED,
            attempts + 1,
            returns,
        )
        assert OfficialScheduleSnapshot.objects.filter(
            mapping=mapping, target_date=DELIVERY_DAY
        ).exists()
        return

    assert (job.last_call, job.last_call_status) == ("plan", "400")
    if shape == "ladder":
        _assert_return(job, 1, due, 1)
        return
    if shape == "returning":
        _assert_return(job, 3, due, 24)
        assert reserve_official_schedule_jobs(job.available_at) == [job.pk]
        assert not _run_for_day(monkeypatch, provider, job, job.available_at)
    assert (job.status, job.automatic_returns, job.retry_until) == (
        EpiasJobStatus.FAILED,
        3,
        DAILY_DEADLINE,
    )
    assert jobs.get().pk == job.pk


def test_a_refused_midnight_lookup_returns_with_the_existing_pauses(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, provider = setup
    mapping = automatic_mapping(system, plant, DELIVERY_DAY, NOW, unit=UNIT)
    enqueue_official_schedule_jobs(MIDNIGHT)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=DELIVERY_DAY)
    provider.refusals["plant_list"] = refused("plant_list", 400)
    now = MIDNIGHT
    for count, delay in ((1, 1), (2, 6)):
        assert not _run_for_day(monkeypatch, provider, job, now)
        _assert_return(job, count, now, delay)
        assert (job.last_call, job.last_call_status) == ("plant_list", "400")
        now = job.available_at
    provider.refusals.clear()
    assert _run_for_day(monkeypatch, provider, job, now)
    assert (job.status, job.last_call, job.last_call_status) == (EpiasJobStatus.SUCCEEDED, "", "")
    assert OfficialScheduleSnapshot.objects.filter(
        mapping=mapping, target_date=DELIVERY_DAY
    ).exists()


def test_empty_midnight_replies_use_the_publication_ladder(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, provider = setup
    mapping = automatic_mapping(system, plant, DELIVERY_DAY, NOW, unit=UNIT)
    enqueue_official_schedule_jobs(MIDNIGHT)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=DELIVERY_DAY)
    provider.available_hours = 0
    now = MIDNIGHT
    for attempts in (1, 2):
        assert not _run_for_day(monkeypatch, provider, job, now)
        assert (job.status, job.last_error, job.automatic_returns, job.attempts) == (
            EpiasJobStatus.PENDING,
            EpiasJobError.UNPUBLISHED_DATA,
            0,
            attempts,
        )
        assert now + timedelta(minutes=30) <= job.available_at <= now + timedelta(minutes=32.5)
        assert (job.last_call, job.last_call_status) == ("", "")
        now = job.available_at
    provider.available_hours = 24
    assert _run_for_day(monkeypatch, provider, job, now)
    assert (job.status, job.attempts) == (EpiasJobStatus.SUCCEEDED, 3)
    assert OfficialScheduleSnapshot.objects.filter(
        mapping=mapping, target_date=DELIVERY_DAY
    ).exists()


def test_backfill_at_midnight_gives_the_delivery_day_its_publication_ladder(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, provider = setup
    mapping = automatic_mapping(system, plant, TODAY, NOW, unit=UNIT)
    now = MIDNIGHT.astimezone(UTC)
    queue_official_schedule_backfill(system.admin, plant.pk, TODAY, DELIVERY_DAY, now=now)
    enqueue_official_schedule_jobs(now)

    jobs = OfficialScheduleJob.objects.filter(mapping=mapping)
    job = jobs.get(target_date=DELIVERY_DAY)
    assert job.retry_until == DAILY_DEADLINE
    assert jobs.get(target_date=TODAY).retry_until is None

    provider.available_hours = 0
    for attempts in (1, 2, 3):
        assert not _run_for_day(monkeypatch, provider, job, now)
        assert (job.status, job.last_error, job.automatic_returns, job.attempts) == (
            EpiasJobStatus.PENDING,
            EpiasJobError.UNPUBLISHED_DATA,
            0,
            attempts,
        )
        assert now + timedelta(minutes=30) <= job.available_at <= now + timedelta(minutes=32.5)
        now = job.available_at
