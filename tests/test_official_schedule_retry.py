from datetime import date, datetime, timedelta
from types import ModuleType

import httpx
import pytest
from django.contrib.auth.models import User
from dramatiq.brokers.stub import StubBroker

from pyracast.background.clock import Clock
from pyracast.epias import AUTH_URL, TIMEZONE, EpiasClient, EpiasError
from pyracast.metering import official_schedule_runtime, official_schedules
from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasJobError,
    EpiasJobStatus,
    OfficialScheduleDiscoveryJob,
    OfficialScheduleJob,
    OfficialScheduleMapping,
)
from pyracast.metering.official_schedule_discovery import (
    dispatch_official_schedule_discovery,
    run_official_schedule_discovery,
)
from pyracast.metering.official_schedule_runtime import (
    reserve_official_schedule_jobs,
    run_official_schedule_job,
)
from pyracast.orchestration.kinds import OFFICIAL_SCHEDULE_DISCOVERY
from pyracast.plants.models import Plant
from tests.support.domain import NOW, System
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.plant_operations import make_plant
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)
DAY = timedelta(days=1)
YESTERDAY = NOW.astimezone(TIMEZONE).date() - DAY


@pytest.fixture
def plant_site(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant]:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0)
    return make_plant(monkeypatch)


def _http_error(status: int, retry_after: int | None) -> EpiasError:
    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        headers = {} if retry_after is None else {"Retry-After": str(retry_after)}
        return httpx.Response(status, headers=headers)

    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        provider = EpiasClient(transport, username=USERNAME, password=PASSWORD)
        with pytest.raises(EpiasError) as caught:
            provider.first_kgup(31, 841, YESTERDAY)
    assert str(caught.value) == "epias_request_failed"
    return caught.value


def _collection(plant: Plant, *, retry_until: datetime | None = None) -> OfficialScheduleJob:
    mapping = OfficialScheduleMapping.objects.get_or_create(plant=plant, starts_on=YESTERDAY - DAY)[
        0
    ]
    return OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=YESTERDAY, available_at=NOW, retry_until=retry_until
    )


def _discovery(plant: Plant, actor: User) -> OfficialScheduleDiscoveryJob:
    meter = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=831,
        eic="40W000000000831Z",
        name="Plant",
        connected_by=actor,
    )
    revision = EpiasConnectionRevision.objects.create(
        connection=meter,
        revision=meter.revision,
        provider_plant_id=meter.provider_plant_id,
        eic=meter.eic,
        connected_at=NOW,
    )
    return OfficialScheduleDiscoveryJob.objects.create(
        connection_revision=revision, available_at=NOW
    )


@pytest.mark.parametrize(
    ("status", "retry_after", "wait"),
    [(429, None, 900), (429, 5, 5), (503, 120, 120), (429, 172_800, 172_800)],
)
def test_provider_cooldown_honors_actual_retry_after_as_a_shared_limit(
    plant_site: tuple[System, Plant],
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    retry_after: int | None,
    wait: int,
) -> None:
    system, plant = plant_site
    first = _collection(plant)
    second = _discovery(sibling_plant(system), system.admin)
    discovery_actor = OFFICIAL_SCHEDULE_DISCOVERY.make_actor(StubBroker())
    error = _http_error(status, retry_after)

    def throttled(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(official_schedule_runtime, "collect_official_schedule", throttled)
    assert not run_official_schedule_job(first.pk, now=NOW)
    first.refresh_from_db()
    shared = first.provider_pause_until
    assert shared is not None
    assert shared == NOW + timedelta(seconds=wait)
    assert (
        dispatch_official_schedule_discovery(
            discovery_actor, now=shared - timedelta(microseconds=1)
        )
        == 0
    )
    assert dispatch_official_schedule_discovery(discovery_actor, now=shared) == 1
    second.refresh_from_db()
    assert second.dispatched_at == shared


@pytest.mark.parametrize("kind", ["discovery", "history"])
def test_rate_limited_job_uses_its_own_backoff_and_recovers_on_a_later_day(
    plant_site: tuple[System, Plant],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    system, plant = plant_site
    target: ModuleType
    if kind == "discovery":
        job: OfficialScheduleJob | OfficialScheduleDiscoveryJob = _discovery(plant, system.admin)
        run = run_official_schedule_discovery
        target = official_schedules
        method = "discover_official_schedule_mapping"
    else:
        job = _collection(plant)
        run = run_official_schedule_job
        target = official_schedule_runtime
        method = "collect_official_schedule"
    error = _http_error(429, 10)

    def throttled(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(target, method, throttled)
    for expected_attempts in (1, 2, 0):
        started = job.available_at
        assert not run(job.pk, now=started)
        job.refresh_from_db()
        assert job.status == EpiasJobStatus.PENDING
        assert job.attempts == expected_attempts
        pause = job.provider_pause_until
        assert pause is not None
        assert pause < job.available_at
        assert not run(job.pk, now=pause)
        if expected_attempts:
            assert timedelta(minutes=30) <= job.available_at - started < 2 * timedelta(hours=1)
        else:
            assert job.available_at - started == DAY

    def recovered(*_args: object, **_kwargs: object) -> object:
        return object()

    monkeypatch.setattr(target, method, recovered)
    if kind == "discovery":
        actor = OFFICIAL_SCHEDULE_DISCOVERY.make_actor(StubBroker())
        assert (
            dispatch_official_schedule_discovery(actor, now=job.available_at - timedelta(seconds=1))
            == 0
        )
        assert dispatch_official_schedule_discovery(actor, now=job.available_at) == 1
    else:
        assert reserve_official_schedule_jobs(job.available_at - timedelta(seconds=1)) == []
        assert reserve_official_schedule_jobs(job.available_at) == [job.pk]
    assert run(job.pk, now=job.available_at)
    job.refresh_from_db()
    assert (job.status, job.attempts) == (EpiasJobStatus.SUCCEEDED, 1)


def test_expiring_daily_job_gets_one_last_dispatch(
    plant_site: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = plant_site
    close = NOW + timedelta(minutes=3)
    expiring = _collection(plant, retry_until=close)
    tomorrow = OfficialScheduleJob.objects.create(
        mapping=expiring.mapping,
        target_date=YESTERDAY + DAY,
        available_at=NOW,
        retry_until=close + DAY,
    )
    calls: list[date] = []

    def unpublished(_mapping: int, target: date, **_kwargs: object) -> None:
        calls.append(target)

    monkeypatch.setattr(official_schedule_runtime, "collect_official_schedule", unpublished)
    assert reserve_official_schedule_jobs(NOW) == [expiring.pk]
    assert not run_official_schedule_job(expiring.pk, now=NOW)
    expiring.refresh_from_db()
    final = close - timedelta(minutes=1)
    assert expiring.available_at == final
    assert expiring.dispatched_at is None
    assert reserve_official_schedule_jobs(final) == [expiring.pk]
    assert not run_official_schedule_job(expiring.pk, now=final)
    expiring.refresh_from_db()
    assert expiring.status == EpiasJobStatus.AWAITING_PUBLICATION
    assert calls == [YESTERDAY, YESTERDAY]
    assert reserve_official_schedule_jobs(final) == [tomorrow.pk]


def test_daily_job_keeps_its_window_when_the_next_retry_fits(
    plant_site: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = plant_site
    deadline = NOW + timedelta(hours=2)
    job = _collection(plant, retry_until=deadline)
    monkeypatch.setattr(
        official_schedule_runtime, "collect_official_schedule", lambda *_a, **_kw: None
    )

    assert not run_official_schedule_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.PENDING
    assert job.retry_until == deadline
    assert NOW + timedelta(minutes=30) <= job.available_at < NOW + timedelta(minutes=31)


@pytest.mark.parametrize("retry_after", [165, 7200])
def test_daily_rate_limit_past_the_last_dispatch_preserves_one_historical_job(
    plant_site: tuple[System, Plant],
    monkeypatch: pytest.MonkeyPatch,
    retry_after: int,
) -> None:
    _, plant = plant_site
    job = _collection(plant, retry_until=NOW + timedelta(minutes=3))
    error = _http_error(429, retry_after)

    def throttled(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(official_schedule_runtime, "collect_official_schedule", throttled)
    assert not run_official_schedule_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.PENDING
    assert job.retry_until is None
    assert job.attempts == 0
    pause = job.provider_pause_until
    assert pause is not None
    assert pause == NOW + timedelta(seconds=retry_after)
    assert reserve_official_schedule_jobs(pause - timedelta(microseconds=1)) == []
    assert job.available_at >= max(NOW + timedelta(minutes=30), pause)
    assert reserve_official_schedule_jobs(job.available_at) == [job.pk]

    def recovered(*_args: object, **_kwargs: object) -> object:
        return object()

    monkeypatch.setattr(official_schedule_runtime, "collect_official_schedule", recovered)
    assert run_official_schedule_job(job.pk, now=job.available_at)
    job.refresh_from_db()
    assert (job.status, job.attempts) == (EpiasJobStatus.SUCCEEDED, 1)
    assert (
        OfficialScheduleJob.objects.filter(mapping=job.mapping, target_date=YESTERDAY).count() == 1
    )


def test_shared_cooldown_defers_only_unattempted_daily_jobs_in_a_bounded_batch(
    plant_site: tuple[System, Plant],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = plant_site
    blocked = _collection(plant, retry_until=NOW + timedelta(minutes=3))
    later = OfficialScheduleJob.objects.create(
        mapping=blocked.mapping,
        target_date=YESTERDAY + DAY,
        available_at=NOW,
        retry_until=NOW + timedelta(minutes=4),
    )
    terminal = OfficialScheduleJob.objects.create(
        mapping=blocked.mapping,
        target_date=YESTERDAY - DAY,
        available_at=NOW,
        retry_until=NOW + timedelta(minutes=3),
        last_error=EpiasJobError.PROVIDER_FAILURE,
        status=EpiasJobStatus.FAILED,
        attempts=1,
    )
    other_plant = _collection(sibling_plant(system))
    error = _http_error(429, 7200)
    calls: list[int] = []

    def throttled(mapping_id: int, _day: date, **_kwargs: object) -> None:
        calls.append(mapping_id)
        raise error

    monkeypatch.setattr(official_schedule_runtime, "collect_official_schedule", throttled)
    assert not run_official_schedule_job(other_plant.pk, now=NOW)
    assert reserve_official_schedule_jobs(NOW) == []
    blocked.refresh_from_db()
    terminal.refresh_from_db()
    resume = NOW + timedelta(hours=2)
    assert blocked.retry_until is None
    assert blocked.available_at == resume
    assert blocked.attempts == 0
    assert OfficialScheduleJob.objects.get(pk=later.pk).retry_until == NOW + timedelta(minutes=4)
    assert terminal.status == EpiasJobStatus.FAILED
    assert reserve_official_schedule_jobs(NOW + timedelta(seconds=30)) == []
    later.refresh_from_db()
    assert later.retry_until is None
    assert later.available_at == resume
    assert calls == [other_plant.mapping_id]
    assert reserve_official_schedule_jobs(resume - timedelta(microseconds=1)) == []
    assert reserve_official_schedule_jobs(resume) == [blocked.pk]
