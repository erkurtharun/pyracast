from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import cast
from zoneinfo import ZoneInfo

import httpx
import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from pyracast.accounts import support
from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, SupportClosing, Tenant
from pyracast.epias import AUTH_URL, EpiasClient, EpiasDay, EpiasReading
from pyracast.metering import operations
from pyracast.metering.jobs import run_epias_job
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobError,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
)
from pyracast.metering.status import get_epias_status
from pyracast.plants.models import Plant, ProductionObservation
from pyracast.regions.models import Region
from tests.support.api import verified_admin
from tests.support.domain import NOW
from tests.support.epias import PASSWORD, PLANT, USERNAME
from tests.support.epias_api import archive_source, connected_source
from tests.support.plant_api import setup_plant
from tests.support.plant_operations import make_plant
from tests.support.support_visits import operator_in_visit, support_headers

pytestmark = pytest.mark.django_db(transaction=True)
DAILY_UPDATE_TIME = datetime(2026, 12, 10, 13, tzinfo=UTC)


def test_production_source_reports_connection_and_archive_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, base, plant = setup_plant()
    _, operator = verified_admin()
    source = f"{base}{plant['id']}/production-source/"
    missing = client.get(source)
    assert missing.status_code == 200
    assert missing.json()["connected"] is False
    assert missing.json()["provider_plant_id"] is None

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text="TGT-test-api")
        return httpx.Response(
            200,
            json={
                "items": [{"id": PLANT.id, "eic": PLANT.eic, "name": PLANT.name, "shortName": "PV"}]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as transport:
        provider = EpiasClient(transport, username=USERNAME, password=PASSWORD)
        monkeypatch.setattr(operations, "get_epias_client", lambda: provider)
        operations.connect_epias(
            plant["id"],
            actor=operator,
            provider_plant_id=PLANT.id,
            expected_eic=cast(str, PLANT.eic),
        )
    connected = client.get(source).json()
    assert connected["connected"] is True
    assert connected["pending_jobs"] == 102
    assert "meter_basis" not in connected
    assert EpiasCollectionJob.objects.filter(source_kind="realtime_generation").count() == 90
    assert EpiasCollectionJob.objects.filter(source_kind="settlement_injection").count() == 12
    job = EpiasCollectionJob.objects.order_by("-target_date").first()
    assert job is not None
    stamp = datetime.combine(job.target_date, time(), ZoneInfo("Europe/Istanbul"))
    data = EpiasDay(
        PLANT,
        job.target_date,
        (
            EpiasReading(stamp, "00:00", Decimal(0), Decimal(0)),
            EpiasReading(stamp + timedelta(hours=1), "01:00", None, None),
        ),
        timezone.now(),
        '{"items":[]}',
    )
    run_epias_job(job.pk, fetch=lambda *_: data)
    assert EpiasSnapshot.objects.filter(job=job).exists()
    assert not ProductionObservation.objects.exists()
    assert client.get(source).json()["archived_days"] == 1
    operations.disconnect_epias(plant["id"], actor=operator)
    assert client.get(source).json()["connected"] is False
    assert client.get(source).json()["archived_days"] == 1


def test_production_source_is_scoped_before_provider_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, base, plant_data = setup_plant()
    source = f"{base}{plant_data['id']}/production-source/"

    def forbidden_provider() -> EpiasClient:
        pytest.fail("Unauthorized requests must not use provider credentials.")

    monkeypatch.setattr(operations, "get_epias_client", forbidden_provider)
    outsider = User.objects.create_user("epias-outsider")
    foreign = Client()
    foreign.force_login(outsider)
    assert foreign.get(source).status_code == 403
    anonymous = Client().get(source)
    assert anonymous.status_code == 401
    assert anonymous.headers["WWW-Authenticate"] == "Session"
    assert anonymous.json() == {
        "code": "not_authenticated",
        "message": "Sign in to continue.",
    }
    plant = Plant.objects.get(pk=plant_data["id"])
    Region.objects.filter(pk=plant.region_id).update(deleted_at=timezone.now())
    assert client.get(source).status_code == 404


def test_connection_status_reports_archived_settlement_dates() -> None:
    connection = connected_source()
    archive_source(connection, "realtime_generation", {8: "20"})
    archive_source(connection, "settlement_injection", {8: "19"})
    status = get_epias_status(
        connection.plant_id,
        access=Member(connection.connected_by),
    )
    assert status.first_settlement_date == date(2020, 1, 1)
    assert status.last_settlement_date == date(2020, 1, 1)


@dataclass(frozen=True)
class DailyJob:
    status: EpiasJobStatus
    age: int = 1
    scheduled_offset: timedelta = timedelta()
    current_identity: bool = True
    source: EpiasSourceKind = EpiasSourceKind.REALTIME_GENERATION
    last_error: EpiasJobError | str = ""

    def create(self, connection: EpiasConnection) -> None:
        scheduled = DAILY_UPDATE_TIME + self.scheduled_offset
        configuration_id = connection.plant.current_configuration_id
        assert configuration_id is not None
        EpiasCollectionJob.objects.create(
            plant_id=connection.plant_id,
            connection=connection,
            configuration_id=configuration_id,
            connection_revision=connection.revision if self.current_identity else 1,
            provider_plant={
                "id": connection.provider_plant_id if self.current_identity else 100,
                "eic": connection.eic if self.current_identity else "40X0000000000002",
            },
            target_date=DAILY_UPDATE_TIME.date() - timedelta(days=self.age),
            scheduled_for=scheduled,
            available_at=scheduled,
            source_kind=self.source,
            status=self.status,
            last_error=self.last_error,
        )


@pytest.mark.parametrize(
    ("has_connection", "connected", "update_failed", "jobs"),
    [
        pytest.param(False, False, False, (), id="never-connected"),
        pytest.param(True, False, False, (DailyJob(EpiasJobStatus.FAILED),), id="disconnected"),
        pytest.param(True, True, False, (), id="no-jobs"),
        pytest.param(True, True, False, (DailyJob(EpiasJobStatus.PENDING),), id="pending"),
        pytest.param(
            True,
            True,
            False,
            (
                DailyJob(
                    EpiasJobStatus.AWAITING_PUBLICATION,
                    40,
                    source=EpiasSourceKind.SETTLEMENT_INJECTION,
                ),
            ),
            id="waiting-for-settlement",
        ),
        pytest.param(
            True,
            True,
            True,
            (DailyJob(EpiasJobStatus.FAILED, last_error=EpiasJobError.PROVIDER_FAILURE),),
            id="initial-daily-failure",
        ),
        pytest.param(
            True,
            True,
            True,
            (DailyJob(EpiasJobStatus.FAILED), DailyJob(EpiasJobStatus.PENDING, 3)),
            id="daily-failure-with-pending-archive",
        ),
        pytest.param(
            True,
            True,
            False,
            (
                DailyJob(EpiasJobStatus.FAILED, 5, timedelta(hours=1)),
                DailyJob(EpiasJobStatus.SUCCEEDED),
            ),
            id="older-repair-failure-with-daily-success",
        ),
        pytest.param(
            True,
            True,
            False,
            (
                DailyJob(EpiasJobStatus.FAILED, 2, -timedelta(days=1)),
                DailyJob(EpiasJobStatus.SUCCEEDED),
            ),
            id="recovered",
        ),
        pytest.param(
            True,
            True,
            False,
            (
                DailyJob(EpiasJobStatus.FAILED, 2, -timedelta(days=1)),
                DailyJob(EpiasJobStatus.PENDING),
            ),
            id="newer-pending",
        ),
        pytest.param(
            True,
            True,
            False,
            (
                DailyJob(EpiasJobStatus.SUCCEEDED, scheduled_offset=-timedelta(hours=2)),
                DailyJob(EpiasJobStatus.SUPERSEDED, last_error=EpiasJobError.PROVIDER_FAILURE),
            ),
            id="superseded-daily-failure",
        ),
        pytest.param(
            True,
            True,
            False,
            (DailyJob(EpiasJobStatus.FAILED, current_identity=False),),
            id="previous-identity-failure",
        ),
    ],
)
def test_production_source_reports_only_connection_and_latest_daily_update(
    monkeypatch: pytest.MonkeyPatch,
    has_connection: bool,
    connected: bool,
    update_failed: bool,
    jobs: tuple[DailyJob, ...],
) -> None:
    system, plant = make_plant(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: DAILY_UPDATE_TIME)
    viewer = User.objects.create_user("production-viewer")
    Membership.objects.create(user=viewer, tenant=system.tenant)
    accounts = [Client(), Client()]
    accounts[0].force_login(system.member)
    accounts[1].force_login(viewer)
    visitor, visit = operator_in_visit(system.tenant)
    url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}"
        f"/plants/{plant.pk}/production-source/"
    )
    if has_connection:
        connection = EpiasConnection.objects.create(
            plant=plant,
            provider_plant_id=803,
            settlement_plant_id=906,
            eic="40X0000000000001",
            name="Private directory identity",
            enabled=connected,
            revision=2,
            connected_by=visit.user,
        )
        for job in jobs:
            job.create(connection)

    def forbidden_provider() -> EpiasClient:
        pytest.fail("Reading production status must not acquire the market account.")

    monkeypatch.setattr(operations, "get_epias_client", forbidden_provider)
    for language in ("en", "tr"):
        for client in (*accounts, visitor):
            headers = {"Accept-Language": language}
            if client is visitor:
                headers.update(support_headers(visitor, visit))
            answer = client.get(url, headers=headers)
            assert answer.status_code == 200, answer.content
            assert answer.json() == {"connected": connected, "update_failed": update_failed}
            assert all(type(value) is bool for value in answer.json().values())


def test_production_source_refuses_unauthorized_sessions_and_support_cannot_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    base = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"
    url = base + "production-source/"

    def forbidden_provider() -> EpiasClient:
        pytest.fail("Unauthorized requests must not use provider credentials.")

    monkeypatch.setattr(operations, "get_epias_client", forbidden_provider)
    foreign_tenant = Tenant.objects.create(name="Other workspace")
    outsider = User.objects.create_user("production-outsider")
    Membership.objects.create(user=outsider, tenant=foreign_tenant)
    foreign = Client()
    foreign.force_login(outsider)
    visitor, visit = operator_in_visit(system.tenant)
    for client in (foreign, visitor):
        response = client.get(url)
        assert response.status_code == 403, response.content

    anonymous = Client().get(url)
    assert anonymous.status_code == 401
    assert anonymous.headers["WWW-Authenticate"] == "Session"
    assert anonymous.json() == {"code": "not_authenticated", "message": "Sign in to continue."}

    headers = support_headers(visitor, visit)
    assert visitor.get(url, headers=headers).status_code == 200
    change = visitor.post(
        base + "production/changes/",
        {
            "configuration_id": plant.current_configuration_id,
            "unit": "MWh",
            "changes": [
                {
                    "starts_at": (NOW - timedelta(hours=1)).isoformat(),
                    "ends_at": NOW.isoformat(),
                    "action": "set",
                    "energy": 0,
                }
            ],
        },
        content_type="application/json",
        headers=headers,
    )
    assert (change.status_code, change.json()["code"]) == (403, "permission_denied")
    assert not ProductionObservation.objects.filter(plant=plant).exists()
    support.close(visit, SupportClosing.LEFT)
    ended = visitor.get(url, headers=headers)
    assert (ended.status_code, ended.json()["code"]) == (403, "support_ended")

    Region.objects.filter(pk=system.region.pk).update(deleted_at=timezone.now())
    member = Client()
    member.force_login(system.member)
    assert member.get(url).status_code == 404
