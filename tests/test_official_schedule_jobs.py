from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from re import search

import pytest
from django.core.exceptions import ValidationError
from django.db import connection, connections, transaction
from django.test import override_settings
from django.urls import reverse
from dramatiq.brokers.stub import StubBroker

from pyracast.background.deadlines import DISPATCH_RESERVATION
from pyracast.epias import (
    CREDENTIALS_MISSING,
    CREDENTIALS_REJECTED,
    TIMEZONE,
    EpiasClient,
    EpiasCredentialsError,
    EpiasError,
    EpiasScheduleUnit,
    OfficialKgupDay,
    OfficialKgupHour,
)
from pyracast.metering import official_schedules
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnectionRevision,
    EpiasJobError,
    EpiasJobStatus,
    OfficialScheduleDiscoveryError,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_discovery import (
    dispatch_official_schedule_discovery,
    run_official_schedule_discovery,
)
from pyracast.metering.official_schedule_gate import SOURCE_LOCK
from pyracast.metering.official_schedule_runtime import (
    claim_official_schedule,
    dispatch_official_schedule,
    reserve_official_schedule_jobs,
    run_official_schedule_job,
)
from pyracast.metering.official_schedule_scheduler import (
    DAY,
    HISTORY_PER_CYCLE,
    enqueue_official_schedule_jobs,
    queue_official_schedule_backfill,
    request_official_schedule_recheck,
)
from pyracast.metering.official_schedules import (
    OfficialScheduleUnitInput,
    configure_official_schedule,
    revoke_official_schedule,
)
from pyracast.orchestration.kinds import OFFICIAL_SCHEDULE, OFFICIAL_SCHEDULE_DISCOVERY
from pyracast.plants.models import Plant
from pyracast.platform_admin import official_schedule_catalog
from pyracast.platform_admin import official_schedules as schedules_console
from tests.support.api import verified_admin
from tests.support.domain import NOW, System
from tests.support.metering import connect
from tests.support.plant_operations import make_plant
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

TODAY = NOW.astimezone(TIMEZONE).date()
UNIT = OfficialScheduleUnitInput(31, 841, "40W000000000841Z")
MOVED_UNIT = OfficialScheduleUnitInput(31, 999, "40W000000000999Z")


class JobProvider(EpiasClient):
    def __init__(self) -> None:
        self.requests: list[date] = []
        self.retrieved_at = NOW
        self.result = Decimal("0")
        self.available_hours = 24
        self.before_reply: Callable[[], None] = lambda: None
        self.error: EpiasError | None = None
        self.catalog_error: EpiasError | None = None
        self.discovery_days: list[date] = []
        self.changed_days: set[date] = set()
        self.organization_lookups = 0
        self.known_units: tuple[OfficialScheduleUnitInput, ...] = (UNIT,)
        self.before_discovery: Callable[[], None] = lambda: None

    def schedule_units(
        self, organization_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        if self.catalog_error is not None:
            raise self.catalog_error
        assert organization_id == UNIT.organization_id
        return tuple(
            EpiasScheduleUnit(unit.uevcb_id, unit.uevcb_eic, "Verified solar block")
            for unit in self.known_units
        )

    def pms_plant_id(
        self, plant_eic: str, target_date: date, *, deadline: float | None = None
    ) -> int:
        self.discovery_days.append(target_date)
        self.before_discovery()
        if self.catalog_error is not None:
            raise self.catalog_error
        return 22

    def pms_schedule_units(
        self, pms_plant_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        assert pms_plant_id == 22
        unit = MOVED_UNIT if target_date in self.changed_days else UNIT
        return (EpiasScheduleUnit(unit.uevcb_id, unit.uevcb_eic, "Verified solar block"),)

    def schedule_organizations(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[int, ...]:
        self.organization_lookups += 1
        return (UNIT.organization_id,)

    def bulk_schedule_units(
        self, organization_ids: Sequence[int], target_date: date, *, deadline: float | None = None
    ) -> tuple[tuple[int, EpiasScheduleUnit], ...]:
        return tuple(
            (identifier, unit)
            for identifier in organization_ids
            for unit in self.schedule_units(identifier, target_date)
        )

    def first_kgup(
        self,
        organization_id: int,
        uevcb_id: int,
        target_date: date,
        *,
        deadline: float | None = None,
    ) -> OfficialKgupDay:
        self.requests.append(target_date)
        self.before_reply()
        if self.error is not None:
            raise self.error
        midnight = datetime.combine(target_date, datetime.min.time(), TIMEZONE).astimezone(UTC)
        return OfficialKgupDay(
            organization_id,
            uevcb_id,
            target_date,
            self.retrieved_at,
            tuple(
                OfficialKgupHour(midnight + timedelta(hours=hour), self.result)
                for hour in range(self.available_hours)
            ),
        )


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant, JobProvider]:
    system, plant = make_plant(monkeypatch)
    provider = JobProvider()
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    return system, plant, provider


def _mapping(
    system: System, plant: Plant, unit: OfficialScheduleUnitInput = UNIT
) -> OfficialScheduleMapping:
    return configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY - 6 * DAY,
        ends_before=None,
        units=(unit,),
    )


def test_daily_scheduler_prioritizes_tomorrow_after_istanbul_publication(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    mapping = _mapping(system, plant)
    broker = StubBroker()
    actor = OFFICIAL_SCHEDULE.make_actor(broker)
    earlier = NOW - timedelta(minutes=1)
    assert dispatch_official_schedule(actor, now=earlier) == 1
    assert not OfficialScheduleJob.objects.filter(mapping=mapping, target_date=TODAY + DAY).exists()
    assert dispatch_official_schedule(actor, now=NOW) == 1
    tomorrow = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY + DAY)
    assert tomorrow.dispatched_at == NOW
    assert OfficialScheduleJob.objects.filter(mapping=mapping, retry_until=None).count() == 6
    assert reserve_official_schedule_jobs(NOW) != [tomorrow.pk]
    assert run_official_schedule_job(tomorrow.pk, now=NOW)
    assert provider.requests == [TODAY + DAY]
    snapshot = OfficialScheduleSnapshot.objects.get(mapping=mapping, target_date=TODAY + DAY)
    assert snapshot.officialschedulehour_set.filter(planned_mwh=0).count() == 24
    assert not run_official_schedule_job(tomorrow.pk, now=NOW)
    assert provider.requests == [TODAY + DAY]


@pytest.mark.parametrize(
    ("hours", "reason"),
    [(0, EpiasJobError.UNPUBLISHED_DATA), (23, EpiasJobError.PARTIAL_DATA)],
)
def test_publication_gaps_retry_then_allow_backfill(
    setup: tuple[System, Plant, JobProvider], hours: int, reason: EpiasJobError
) -> None:
    system, plant, provider = setup
    mapping = _mapping(system, plant)
    provider.available_hours = hours
    day = TODAY - DAY
    assert queue_official_schedule_backfill(system.admin, plant.pk, day, day, now=NOW) == 1
    assert queue_official_schedule_backfill(system.admin, plant.pk, day, day, now=NOW) == 0
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=day)
    for expected in (1, 2, 3):
        current = job.available_at
        assert not run_official_schedule_job(job.pk, now=current)
        job.refresh_from_db()
        assert job.attempts == expected
        assert job.last_error == reason
    assert not OfficialScheduleSnapshot.objects.exists()
    assert job.status == EpiasJobStatus.AWAITING_PUBLICATION
    retry = job.available_at + timedelta(hours=1)
    assert queue_official_schedule_backfill(system.admin, plant.pk, day, day, now=retry) == 1
    provider.available_hours = 24
    assert run_official_schedule_job(job.pk, now=retry)
    assert queue_official_schedule_backfill(system.admin, plant.pk, day, day, now=retry) == 0
    assert OfficialScheduleSnapshot.objects.count() == 1


def test_single_active_request_and_retry_after_delay_other_plants(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    mapping = _mapping(system, plant)
    first_day, second_day = TODAY - 2 * DAY, TODAY - DAY
    assert (
        queue_official_schedule_backfill(system.admin, plant.pk, first_day, second_day, now=NOW)
        == 2
    )
    first = OfficialScheduleJob.objects.get(mapping=mapping, target_date=first_day)
    second = OfficialScheduleJob.objects.get(mapping=mapping, target_date=second_day)
    blocked: list[bool] = []

    def try_second_connection() -> bool:
        try:
            return claim_official_schedule(second.pk, NOW) is None
        finally:
            connections["default"].close()

    def competing_worker() -> None:
        with ThreadPoolExecutor(max_workers=1) as workers:
            blocked.append(workers.submit(try_second_connection).result(timeout=5))

    provider.before_reply = competing_worker
    provider.error = EpiasError("http_429", retry_after_seconds=7200)
    assert not run_official_schedule_job(first.pk, now=NOW)
    assert blocked == [True]
    assert provider.requests == [first_day]
    first.refresh_from_db()
    assert first.provider_pause_until == first.available_at
    assert first.available_at >= NOW + timedelta(hours=2)
    assert reserve_official_schedule_jobs(NOW + timedelta(hours=1)) == []
    assert claim_official_schedule(second.pk, NOW + timedelta(hours=1)) is None
    provider.before_reply = lambda: None
    provider.error = None
    assert run_official_schedule_job(second.pk, now=first.available_at)


def test_revoked_mapping_cannot_publish_from_inflight_response(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    mapping = _mapping(system, plant)
    day = TODAY - DAY
    assert queue_official_schedule_backfill(system.admin, plant.pk, day, day, now=NOW) == 1
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=day)

    def revoke() -> None:
        assert revoke_official_schedule(mapping.pk, actor=system.admin)

    provider.before_reply = revoke
    assert not run_official_schedule_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.SUPERSEDED
    assert not OfficialScheduleSnapshot.objects.exists()


def test_operator_rechecks_one_saved_plan_without_duplicating_unchanged_snapshots(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    mapping = _mapping(system, plant)
    day = TODAY - DAY
    assert queue_official_schedule_backfill(system.admin, plant.pk, day, day, now=NOW) == 1
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=day)
    assert run_official_schedule_job(job.pk, now=NOW)
    now = NOW + timedelta(hours=1)
    assert request_official_schedule_recheck(system.admin, plant.pk, day, now=now)
    assert not request_official_schedule_recheck(system.admin, plant.pk, day, now=now)
    provider.retrieved_at = now
    assert run_official_schedule_job(job.pk, now=now)
    assert OfficialScheduleSnapshot.objects.filter(mapping=mapping, target_date=day).count() == 1
    assert not request_official_schedule_recheck(system.admin, plant.pk, day, now=now)
    now += timedelta(hours=1)
    provider.retrieved_at = now
    provider.result = Decimal("3")
    assert request_official_schedule_recheck(system.admin, plant.pk, day, now=now)
    assert run_official_schedule_job(job.pk, now=now)
    assert OfficialScheduleSnapshot.objects.filter(mapping=mapping, target_date=day).count() == 2
    assert provider.requests == [day, day, day]


def test_platform_operator_maps_and_requests_covered_history(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, _plant, _provider = setup
    client, actor = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    plant_page = reverse("admin:workspace_plant", args=(system.region.pk,))
    assert url.encode() in client.get(plant_page).content
    first, last = TODAY - 2 * DAY, TODAY - DAY
    payload = {
        "action": "map",
        "starts_on": first.isoformat(),
        "organization_id": UNIT.organization_id,
        "uevcb_id": UNIT.uevcb_id,
        "uevcb_eic": UNIT.uevcb_eic,
    }
    response = client.post(url, payload, follow=True)
    assert response.status_code == 200
    assert b"Verified solar block" in response.content
    assert OfficialScheduleMapping.objects.get().configured_by == actor
    history = client.get(url).content
    assert b"Verified market unit in use" in history
    assert b"Fetch missing days" in history
    assert b'name="uevcb_id"' not in history
    rejected = client.post(url, {"action": "backfill", "first": first - DAY, "last": last})
    assert rejected.status_code == 400
    assert b"Every requested day needs a verified" in rejected.content
    accepted = client.post(url, {"action": "backfill", "first": first, "last": last}, follow=True)
    assert accepted.status_code == 200
    assert accepted.redirect_chain == [(f"{url}?first={first}&last={last}#history-result", 302)]
    assert accepted.context["progress"].requested == accepted.context["progress"].queued == 2
    assert accepted.context["progress"].missing == 2
    assert b"Collection progress" in accepted.content


def test_history_screen_tracks_connection_and_verification_state(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _provider = setup
    client, _actor = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    setup_url = reverse("admin:workspace_plant", args=(system.region.pk,))

    disconnected = client.get(url).content.decode()
    assert "No active EPİAŞ connection." in disconnected
    assert f'href="{setup_url}#epias-title"' in disconnected
    assert "Fetch missing days" not in disconnected
    assert "Verify saved day again" not in client.get(f"{url}?advanced=1").content.decode()

    historical = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY - 2 * DAY,
        ends_before=TODAY,
        units=(UNIT,),
    )
    page = client.get(url).content.decode()
    assert "Collection is available for previously verified dates." in page
    assert "Fetch missing days" in page
    assert revoke_official_schedule(historical.pk, actor=system.admin)

    meter = connect(plant, system.admin)
    pending = client.get(url).content.decode()
    assert "Verifying the EPİAŞ connection." in pending
    assert "Open EPİAŞ settings" not in pending
    assert "Fetch missing days" not in pending
    assert dispatch_official_schedule_discovery(
        OFFICIAL_SCHEDULE_DISCOVERY.make_actor(StubBroker()), now=NOW
    )
    discovery = ScheduleDiscoveryJob.objects.get(connection_revision__connection=meter)
    discovery.last_error = OfficialScheduleDiscoveryError.PROVIDER_FAILURE
    discovery.save(update_fields=("last_error",))

    unavailable = client.get(url).content.decode()
    assert "EPİAŞ verification is currently unavailable." in unavailable
    assert "Review mapping" not in unavailable


def test_missing_and_rejected_credentials_pause_without_spending_attempts(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    mapping = _mapping(system, plant)
    day = TODAY - DAY
    queue_official_schedule_backfill(system.admin, plant.pk, day, day, now=NOW)
    job = OfficialScheduleJob.objects.get(mapping=mapping)
    for error, reason in (
        (CREDENTIALS_MISSING, EpiasJobError.CREDENTIALS_MISSING),
        (CREDENTIALS_REJECTED, EpiasJobError.CREDENTIALS_REJECTED),
    ):
        provider.error = EpiasCredentialsError(error)
        assert not run_official_schedule_job(job.pk, now=job.available_at)
        job.refresh_from_db()
        assert job.status == EpiasJobStatus.PENDING
        assert job.attempts == 0
        assert job.last_error == reason
        assert job.provider_pause_until == job.available_at
    provider.error = EpiasError("permanent_invalid_response", retryable=False)
    assert not run_official_schedule_job(job.pk, now=job.available_at)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.FAILED
    assert job.last_error == EpiasJobError.PROVIDER_FAILURE


def test_archived_terminal_or_unavailable_job_reconciles_without_a_provider_call(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    mapping = _mapping(system, plant)
    far_past = TODAY - 6 * DAY
    queue_official_schedule_backfill(system.admin, plant.pk, far_past, TODAY, now=NOW)
    rows = list(OfficialScheduleJob.objects.filter(mapping=mapping).order_by("target_date"))
    OfficialScheduleSnapshot.objects.create(
        mapping=mapping, target_date=rows[0].target_date, retrieved_at=NOW, content_sha256="0" * 64
    )
    rows[1].status = EpiasJobStatus.AWAITING_PUBLICATION
    rows[1].last_error = EpiasJobError.PARTIAL_DATA
    rows[1].save()
    OfficialScheduleJob.objects.filter(pk=rows[2].pk).update(
        retry_until=NOW, status=EpiasJobStatus.FAILED, last_error=EpiasJobError.PROVIDER_FAILURE
    )
    OfficialScheduleJob.objects.filter(pk=rows[3].pk).update(attempts=3)
    OfficialScheduleJob.objects.filter(pk=rows[4].pk).update(available_at=NOW + DAY)

    assert all(claim_official_schedule(job.pk, NOW) is None for job in rows[:5])
    for job in rows[:5]:
        job.refresh_from_db()
    assert [(job.status, job.last_error) for job in rows[:5]] == [
        (EpiasJobStatus.SUCCEEDED, ""),
        (EpiasJobStatus.AWAITING_PUBLICATION, EpiasJobError.PARTIAL_DATA),
        (EpiasJobStatus.FAILED, EpiasJobError.PROVIDER_FAILURE),
        (EpiasJobStatus.FAILED, EpiasJobError.ATTEMPTS_EXHAUSTED),
        (EpiasJobStatus.PENDING, ""),
    ]
    assert revoke_official_schedule(mapping.pk, actor=system.admin)
    assert claim_official_schedule(rows[5].pk, NOW) is None
    rows[5].refresh_from_db()
    assert rows[5].status == EpiasJobStatus.SUPERSEDED
    assert claim_official_schedule(0, NOW) is None
    assert provider.requests == []


def test_lost_broker_reservation_is_repeated_and_actor_delivers(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    mapping = _mapping(system, plant)
    day = TODAY - DAY
    queue_official_schedule_backfill(system.admin, plant.pk, day, day, now=NOW)
    job = OfficialScheduleJob.objects.get(mapping=mapping)
    assert reserve_official_schedule_jobs(NOW) == [job.pk]
    assert reserve_official_schedule_jobs(NOW + timedelta(seconds=30)) == []
    assert reserve_official_schedule_jobs(NOW + DISPATCH_RESERVATION) == [job.pk]
    actor = OFFICIAL_SCHEDULE.make_actor(StubBroker())
    actor(job.pk)
    assert provider.requests == [day]
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.SUCCEEDED


def test_advisory_gate_and_replaced_lease_prevent_a_stale_publish(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    mapping = _mapping(system, plant)
    day = TODAY - DAY
    queue_official_schedule_backfill(system.admin, plant.pk, day, day, now=NOW)
    job = OfficialScheduleJob.objects.get(mapping=mapping)

    def another_dispatch() -> list[int]:
        try:
            return reserve_official_schedule_jobs(NOW)
        finally:
            connections["default"].close()

    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [SOURCE_LOCK])
        with ThreadPoolExecutor(max_workers=1) as workers:
            assert workers.submit(another_dispatch).result(timeout=5) == []

    def replace_expired_lease() -> None:
        OfficialScheduleJob.objects.filter(pk=job.pk).update(lease_expires_at=NOW)
        assert claim_official_schedule(job.pk, NOW) is not None

    provider.before_reply = replace_expired_lease
    assert not run_official_schedule_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.RUNNING
    assert job.attempts == 2
    assert not OfficialScheduleSnapshot.objects.exists()


def test_schedule_name_authority_visible_and_unchanged_plan_recheck_is_coalesced(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    mapping = _mapping(system, plant)
    day = TODAY - DAY
    client, _actor = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    assert client.post(url, {"action": "recheck", "day": day}).status_code == 400
    assert official_schedules.collect_official_schedule(mapping.pk, day, client=provider)
    assert client.post(url, {"action": "recheck", "day": day}).status_code == 302
    response = client.post(url, {"action": "recheck", "day": day}, follow=True)
    assert response.context["recheck_job"].status == EpiasJobStatus.PENDING
    assert b"Verification is already queued" in response.content
    assert b"Verified solar block" in response.content
    assert b"Verify saved day again" in client.get(f"{url}?day={day}").content
    assert client.post(url, {"action": "revoke", "mapping": "bad-id"}).status_code == 404
    assert client.post(url, {"action": "revoke", "mapping": "0"}).status_code == 404
    assert client.post(url, {"action": "revoke", "mapping": mapping.pk}).status_code == 302
    assert client.post(url, {"action": "revoke", "mapping": mapping.pk}).status_code == 302
    assert OfficialScheduleSnapshot.objects.filter(mapping=mapping, target_date=day).exists()


@override_settings(USE_THOUSAND_SEPARATOR=True)
def test_console_revokes_a_mapping_from_the_rendered_form_in_turkish(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _provider = setup
    mapping = OfficialScheduleMapping.objects.create(
        pk=12_345, plant=plant, starts_on=TODAY - DAY, configured_by=system.admin
    )
    client, _actor = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    response = client.get(f"{url}?advanced=1", headers={"Accept-Language": "tr"})
    assert response.status_code == 200
    assert response.headers["Content-Language"] == "tr"
    field = search(
        rb'name="action" value="revoke">\s*<input type="hidden" name="mapping" value="([^"]+)"',
        response.content,
    )
    assert field is not None
    response = client.post(url, {"action": "revoke", "mapping": field[1].decode("ascii")})
    assert response.status_code == 302
    mapping.refresh_from_db()
    assert mapping.revoked_at is not None


def test_console_checks_market_identity_and_operator_proof_before_queueing(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _provider = setup
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    client, unconfirmed = verified_admin(confirmed=False)
    assert (
        client.post(url, {"action": "backfill", "first": TODAY, "last": TODAY}).status_code == 403
    )
    assert not OfficialScheduleJob.objects.exists()
    assert not OfficialScheduleMapping.objects.exists()
    unconfirmed.username = "unconfirmed-operator"
    unconfirmed.save(update_fields=("username",))
    client, _actor = verified_admin()
    payload: dict[str, str | int] = {
        "action": "map",
        "starts_on": (TODAY - DAY).isoformat(),
        "organization_id": UNIT.organization_id,
        "uevcb_id": UNIT.uevcb_id + 1,
        "uevcb_eic": UNIT.uevcb_eic,
        "basis": "net_export",
    }
    response = client.post(url, payload)
    assert response.status_code == 400
    assert b"do not match the catalog" in response.content
    row = f"{UNIT.organization_id},{UNIT.uevcb_id},{UNIT.uevcb_eic}"
    for units in ("invalid", "\uff11,2,example", "\n\n".join([row] * 8)):
        assert client.post(url, payload | {"additional_units": units}).status_code == 400
    assert not OfficialScheduleMapping.objects.exists()
    assert (
        client.post(url, {"action": "backfill", "first": TODAY, "last": TODAY + DAY}).status_code
        == 400
    )
    with pytest.raises(ValidationError, match="Choose up to 366"):
        queue_official_schedule_backfill(system.admin, plant.pk, TODAY, TODAY + DAY, now=NOW)


def test_history_seed_batches_are_bounded_and_cover_waiting_mappings(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _provider = setup
    beginning = TODAY - 60 * DAY
    mappings = [
        configure_official_schedule(
            plant.pk,
            actor=system.admin,
            starts_on=beginning + step * 6 * DAY,
            ends_before=beginning + (step + 1) * 6 * DAY,
            units=(UNIT,),
        )
        for step in range(9)
    ]
    enqueue_official_schedule_jobs(NOW)
    assert OfficialScheduleJob.objects.count() == HISTORY_PER_CYCLE
    assert not OfficialScheduleJob.objects.filter(mapping=mappings[-1]).exists()
    enqueue_official_schedule_jobs(NOW)
    assert OfficialScheduleJob.objects.filter(mapping=mappings[-1]).count() == 3
    assert OfficialScheduleJob.objects.filter(mapping=mappings[0]).count() == 6


def test_catalog_lets_operator_select_an_exact_unit_and_save_after_revalidation(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, _plant, provider = setup
    monkeypatch.setattr(official_schedule_catalog, "get_epias_client", lambda: provider)
    client, actor = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    day = (TODAY - DAY).isoformat()
    identity = f"{UNIT.uevcb_id},{UNIT.uevcb_eic}"
    form = {"organization_id": UNIT.organization_id, "effective_date": day}
    results = client.post(url, form | {"action": "catalog", "unit": ""})
    assert results.status_code == 200
    assert b"Verified solar block" in results.content
    assert identity.encode() in results.content
    assert not OfficialScheduleMapping.objects.exists()
    empty = client.post(url, form | {"action": "catalog", "unit": "559"})
    assert empty.status_code == 200
    assert b"No matching verifiable units" in empty.content
    assert client.post(url, form | {"action": "select", "unit": "invalid"}).status_code == 400
    selected = client.post(url, form | {"action": "select", "unit": identity})
    assert selected.status_code == 200
    assert b'type="hidden" name="organization_id" value="31"' in selected.content
    assert b'type="hidden" name="uevcb_id" value="841"' in selected.content
    assert b"Find market units" not in selected.content
    assert selected.context["mapping_form"].initial["uevcb_eic"] == UNIT.uevcb_eic
    assert not OfficialScheduleMapping.objects.exists()

    provider.catalog_error = EpiasCredentialsError(CREDENTIALS_MISSING)
    unavailable = client.post(url, form | {"action": "catalog", "unit": ""})
    assert unavailable.status_code == 400
    assert b"provider credentials" in unavailable.content
    mapping = selected.context["mapping_form"].initial
    assert client.post(url, mapping | {"action": "map"}).status_code == 400
    assert not OfficialScheduleMapping.objects.exists()

    provider.catalog_error = None
    assert client.post(url, mapping | {"action": "map"}).status_code == 302
    assert OfficialScheduleMapping.objects.get().configured_by == actor


@pytest.mark.parametrize(
    ("action", "operation"),
    [
        ("map", "configure_official_schedule"),
        ("backfill", "queue_official_schedule_backfill"),
        ("recheck", "request_official_schedule_recheck"),
    ],
)
def test_console_reports_a_plant_that_changed_during_an_operation(
    setup: tuple[System, Plant, JobProvider],
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    operation: str,
) -> None:
    system, _plant, _provider = setup
    client, _actor = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))

    def scope_changed(*_args: object, **_kwargs: object) -> None:
        raise Plant.DoesNotExist

    monkeypatch.setattr(schedules_console, operation, scope_changed)
    payload: dict[str, dict[str, str | int | date]] = {
        "map": {
            "starts_on": TODAY - DAY,
            "organization_id": UNIT.organization_id,
            "uevcb_id": UNIT.uevcb_id,
            "uevcb_eic": UNIT.uevcb_eic,
        },
        "backfill": {"first": TODAY - DAY, "last": TODAY - DAY},
        "recheck": {"day": TODAY - DAY},
    }
    response = client.post(url, payload[action] | {"action": action})
    assert response.status_code == 400
    assert b"The plant changed" in response.content


def test_existing_production_connection_bootstraps_recent_history_and_basis_can_be_confirmed(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    meter = connect(plant, system.admin)
    pending_production = EpiasCollectionJob.objects.filter(connection=meter).count()
    broker = StubBroker()
    discovery = OFFICIAL_SCHEDULE_DISCOVERY.make_actor(broker)
    plans = OFFICIAL_SCHEDULE.make_actor(broker)
    assert dispatch_official_schedule_discovery(discovery, now=NOW) == 1
    assert dispatch_official_schedule_discovery(discovery, now=NOW) == 0
    job = ScheduleDiscoveryJob.objects.get(connection_revision__connection=meter)
    discovery(job.pk)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.SUCCEEDED
    mapping = OfficialScheduleMapping.objects.get(plant=plant)
    assert mapping.connection_revision_id == job.connection_revision_id
    assert mapping.configured_by_id is None
    assert mapping.measurement_basis is None
    assert mapping.starts_on < TODAY - DAY
    assert provider.discovery_days == [TODAY]
    assert provider.organization_lookups == 1
    assert dispatch_official_schedule_discovery(discovery, now=NOW) == 0
    assert dispatch_official_schedule(plans, now=NOW) == 1
    tomorrow = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY + DAY)
    yesterday = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY - DAY)
    assert tomorrow.dispatched_at == NOW
    assert run_official_schedule_job(tomorrow.pk, now=NOW)
    assert run_official_schedule_job(yesterday.pk, now=NOW)
    assert OfficialScheduleSnapshot.objects.filter(mapping=mapping).count() == 2
    assert provider.discovery_days == [TODAY, TODAY + DAY, TODAY - DAY]
    assert provider.organization_lookups == 3
    assert provider.requests == [TODAY + DAY, TODAY - DAY]
    assert EpiasCollectionJob.objects.filter(connection=meter).count() == pending_production

    client, actor = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    page = client.get(url)
    assert "Plans are collected automatically from your EPİAŞ connection." in page.content.decode()
    assert b"Fetch missing days" in page.content
    assert b"Confirm measured-energy comparison basis" not in page.content
    assert b"Verify saved day again" not in page.content
    advanced = client.get(f"{url}?advanced=1")
    assert b"Verified from the EP" in advanced.content
    assert b"Confirm measured-energy comparison basis" in advanced.content
    assert b"Verify saved day again" in advanced.content
    response = client.post(
        url,
        {
            "action": "confirm_basis",
            "mapping": mapping.pk,
            "starts_on": TODAY - DAY,
            "basis": "net_export",
        },
    )
    assert response.status_code == 302
    confirmed = mapping.basis_confirmations.get()
    assert confirmed.confirmed_by == actor
    assert confirmed.starts_on == TODAY - DAY
    assert OfficialScheduleSnapshot.objects.filter(mapping=mapping).count() == 2
    job.last_error = OfficialScheduleDiscoveryError.MAPPING_CHANGED
    job.save(update_fields=("last_error",))
    changed = client.get(url).content.decode()
    assert f'href="{url}?advanced=1#catalog-title"' in changed
    assert "Plans are collected automatically from your EPİAŞ connection." not in changed
    assert "Fetch missing days" in changed
    job.last_error = ""
    job.save(update_fields=("last_error",))
    assert revoke_official_schedule(mapping.pk, actor=system.admin)
    revoked = client.get(url).content.decode()
    assert "Review mapping" in revoked
    assert "Fetch missing days" not in revoked


def test_discovery_defers_to_manual_mapping_and_later_connection_revision(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    meter = connect(plant, system.admin)
    discovery = OFFICIAL_SCHEDULE_DISCOVERY.make_actor(StubBroker())
    manual = _mapping(system, plant)
    assert dispatch_official_schedule_discovery(discovery, now=NOW) == 0
    assert revoke_official_schedule(manual.pk, actor=system.admin)
    assert dispatch_official_schedule_discovery(discovery, now=NOW) == 1
    old_job = ScheduleDiscoveryJob.objects.get(connection_revision__connection=meter)

    def replace_connection() -> None:
        meter.revision += 1
        meter.save(update_fields=("revision",))
        EpiasConnectionRevision.objects.create(
            connection=meter,
            revision=meter.revision,
            provider_plant_id=meter.provider_plant_id,
            eic=meter.eic,
            connected_at=NOW,
        )

    provider.before_discovery = replace_connection
    assert not run_official_schedule_discovery(old_job.pk, now=NOW)
    old_job.refresh_from_db()
    assert old_job.status == EpiasJobStatus.SUPERSEDED
    assert not OfficialScheduleMapping.objects.filter(revoked_at__isnull=True).exists()
    provider.before_discovery = lambda: None
    assert dispatch_official_schedule_discovery(discovery, now=NOW) == 1
    new_job = ScheduleDiscoveryJob.objects.get(connection_revision__revision=2)
    assert run_official_schedule_discovery(new_job.pk, now=NOW)


def test_discovery_retry_after_applies_to_collection_and_ambiguous_needs_operator(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    meter = connect(plant, system.admin)
    manual = _mapping(system, sibling_plant(system))
    due = OfficialScheduleJob.objects.create(
        mapping=manual, target_date=TODAY - DAY, available_at=NOW
    )
    discovery = OFFICIAL_SCHEDULE_DISCOVERY.make_actor(StubBroker())
    assert dispatch_official_schedule_discovery(discovery, now=NOW) == 1
    job = ScheduleDiscoveryJob.objects.get(connection_revision__connection=meter)
    provider.catalog_error = EpiasError("provider_limit", retry_after_seconds=7200)
    assert not run_official_schedule_discovery(job.pk, now=NOW)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.PENDING
    assert job.available_at >= NOW + timedelta(hours=2)
    assert reserve_official_schedule_jobs(NOW + timedelta(hours=1)) == []
    assert not run_official_schedule_job(due.pk, now=NOW + timedelta(hours=1))
    provider.catalog_error = EpiasError("epias_schedule_discovery_ambiguous", retryable=False)
    assert not run_official_schedule_discovery(job.pk, now=job.available_at)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.FAILED
    assert job.last_error == OfficialScheduleDiscoveryError.AMBIGUOUS
    assert dispatch_official_schedule_discovery(discovery, now=NOW + 3 * DAY) == 0
    assert not OfficialScheduleMapping.objects.filter(plant=plant).exists()
    client, _actor = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    assert b"Review mapping" in client.get(url).content
    advanced = client.get(f"{url}?advanced=1").content
    assert b"Multiple market units or organizations matched" in advanced


def test_confirmed_current_identity_change_holds_daily_until_effective_manual_mapping(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    meter = connect(plant, system.admin)
    discovery = OFFICIAL_SCHEDULE_DISCOVERY.make_actor(StubBroker())
    assert dispatch_official_schedule_discovery(discovery, now=NOW) == 1
    discovery_job = ScheduleDiscoveryJob.objects.get(connection_revision__connection=meter)
    assert run_official_schedule_discovery(discovery_job.pk, now=NOW)
    mapping = OfficialScheduleMapping.objects.get(plant=plant)
    enqueue_official_schedule_jobs(NOW)
    historical = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY - DAY)
    stale_history = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY - 2 * DAY)
    tomorrow = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY + DAY)
    provider.changed_days.update((tomorrow.target_date, stale_history.target_date))
    assert run_official_schedule_job(historical.pk, now=NOW)
    assert not run_official_schedule_job(stale_history.pk, now=NOW)
    discovery_job.refresh_from_db()
    assert discovery_job.status == EpiasJobStatus.SUCCEEDED
    assert not run_official_schedule_job(tomorrow.pk, now=NOW)
    discovery_job.refresh_from_db()
    assert discovery_job.last_error == OfficialScheduleDiscoveryError.MAPPING_CHANGED
    enqueue_official_schedule_jobs(NOW + DAY)
    assert not OfficialScheduleJob.objects.filter(
        mapping=mapping, target_date=TODAY + 2 * DAY
    ).exists()
    assert OfficialScheduleSnapshot.objects.get(mapping=mapping).target_date == TODAY - DAY

    provider.known_units = (UNIT, MOVED_UNIT)
    later = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY + DAY,
        ends_before=None,
        units=(MOVED_UNIT,),
    )
    enqueue_official_schedule_jobs(NOW + DAY)
    assert OfficialScheduleJob.objects.filter(mapping=later, target_date=TODAY + 2 * DAY).exists()
    assert OfficialScheduleSnapshot.objects.get(mapping=mapping).target_date == TODAY - DAY


def test_daily_reservation_precedes_discovery_and_discovery_precedes_history(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    meter = connect(plant, system.admin)
    provider.known_units = (UNIT, MOVED_UNIT)
    manual = _mapping(system, sibling_plant(system), MOVED_UNIT)
    daily = OfficialScheduleJob.objects.create(
        mapping=manual,
        target_date=TODAY + DAY,
        available_at=NOW,
        retry_until=NOW + DAY,
    )
    history = OfficialScheduleJob.objects.create(
        mapping=manual, target_date=TODAY - DAY, available_at=NOW, retry_until=NOW
    )
    assert reserve_official_schedule_jobs(NOW) == [daily.pk]
    actor = OFFICIAL_SCHEDULE_DISCOVERY.make_actor(StubBroker())
    assert dispatch_official_schedule_discovery(actor, now=NOW) == 0
    job = ScheduleDiscoveryJob.objects.get(connection_revision__connection=meter)
    assert job.dispatched_at is None
    assert reserve_official_schedule_jobs(NOW) == []
    assert run_official_schedule_job(daily.pk, now=NOW)
    assert dispatch_official_schedule_discovery(actor, now=NOW) == 1

    # A worker that died after committing the mapping resumes without a second catalog query.
    confirmed = official_schedules.discover_official_schedule_mapping(
        meter.pk, meter.revision, now=NOW, client=provider
    )
    assert confirmed is not None
    assert not run_official_schedule_discovery(job.pk, now=NOW)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.SUCCEEDED
    assert provider.organization_lookups == 1
    assert reserve_official_schedule_jobs(NOW) == [history.pk]
    assert run_official_schedule_job(history.pk, now=NOW)
    history.refresh_from_db()
    assert history.retry_until is None


def test_discovery_credentials_and_transport_errors_retry_with_bounded_attempts(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    meter = connect(plant, system.admin)
    actor = OFFICIAL_SCHEDULE_DISCOVERY.make_actor(StubBroker())
    assert dispatch_official_schedule_discovery(actor, now=NOW) == 1
    job = ScheduleDiscoveryJob.objects.get(connection_revision__connection=meter)
    provider.catalog_error = EpiasCredentialsError(CREDENTIALS_MISSING)
    assert not run_official_schedule_discovery(job.pk, now=NOW)
    job.refresh_from_db()
    assert job.attempts == 0
    assert job.last_error == OfficialScheduleDiscoveryError.CREDENTIALS_UNAVAILABLE
    assert not run_official_schedule_discovery(job.pk, now=NOW)
    assert dispatch_official_schedule_discovery(actor, now=NOW) == 0

    def transport_error() -> None:
        raise ConnectionError

    provider.catalog_error = None
    provider.before_discovery = transport_error
    for attempts in (1, 2, 3):
        assert not run_official_schedule_discovery(job.pk, now=job.available_at)
        job.refresh_from_db()
        assert job.attempts == attempts
        assert job.last_error == OfficialScheduleDiscoveryError.PROVIDER_FAILURE
    assert job.status == EpiasJobStatus.FAILED
    assert not run_official_schedule_discovery(job.pk, now=job.available_at)
    assert not run_official_schedule_discovery(0, now=job.available_at)


def test_exhausted_or_unavailable_discovery_cannot_start_another_provider_request(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    meter = connect(plant, system.admin)
    actor = OFFICIAL_SCHEDULE_DISCOVERY.make_actor(StubBroker())
    assert dispatch_official_schedule_discovery(actor, now=NOW) == 1
    job = ScheduleDiscoveryJob.objects.get(connection_revision__connection=meter)
    job.available_at = NOW + DAY
    job.save(update_fields=("available_at",))
    assert not run_official_schedule_discovery(job.pk, now=NOW)
    meter.enabled = False
    meter.save(update_fields=("enabled",))
    assert not run_official_schedule_discovery(job.pk, now=NOW + DAY)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.SUPERSEDED
    meter.enabled = True
    meter.save(update_fields=("enabled",))
    assert dispatch_official_schedule_discovery(actor, now=NOW + DAY) == 1
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.PENDING
    job.attempts = 3
    job.save(update_fields=("attempts",))
    assert not run_official_schedule_discovery(job.pk, now=NOW + DAY)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.FAILED
    assert provider.discovery_days == []


def test_superseded_discovery_lease_cannot_publish_and_is_recoverable(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    meter = connect(plant, system.admin)
    actor = OFFICIAL_SCHEDULE_DISCOVERY.make_actor(StubBroker())
    assert dispatch_official_schedule_discovery(actor, now=NOW) == 1
    job = ScheduleDiscoveryJob.objects.get(connection_revision__connection=meter)

    def expire_lease() -> None:
        ScheduleDiscoveryJob.objects.filter(pk=job.pk).update(lease_expires_at=NOW)

    provider.before_discovery = expire_lease
    assert not run_official_schedule_discovery(job.pk, now=NOW)
    assert not OfficialScheduleMapping.objects.exists()
    provider.before_discovery = lambda: None
    assert run_official_schedule_discovery(job.pk, now=NOW + timedelta(seconds=1))
    assert OfficialScheduleMapping.objects.get(plant=plant).configured_by_id is None


def test_console_disallows_basis_confirmation_outside_the_automatic_mapping_scope(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, _provider = setup
    mapping = _mapping(system, plant)
    client, _actor = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    payload = {
        "action": "confirm_basis",
        "mapping": mapping.pk,
        "starts_on": TODAY - DAY,
        "basis": "ac_generation",
    }
    rejected = client.post(url, payload)
    assert rejected.status_code == 400
    assert b"Choose a valid effective date range" in rejected.content
    assert not mapping.basis_confirmations.exists()

    def scope_changed(*_args: object, **_kwargs: object) -> None:
        raise Plant.DoesNotExist

    monkeypatch.setattr(official_schedules, "confirm_official_schedule_basis", scope_changed)
    assert b"The plant changed" in client.post(url, payload).content
