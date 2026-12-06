from datetime import timedelta
from html import unescape
from importlib import import_module
from re import findall
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from allauth.mfa.models import Authenticator
from django.apps import apps
from django.contrib import messages
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership
from pyracast.connections.models import SiteBinding
from pyracast.epias import (
    CREDENTIALS_MISSING,
    CREDENTIALS_REJECTED,
    EpiasCredentialsError,
    EpiasError,
    EpiasPlant,
)
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
)
from pyracast.orchestration import dispatcher
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.approval import approve_region
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant, PlantEvent
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_changes import (
    AuditContext,
    ObservationInput,
    ProductionChange,
    change_production,
    import_observations,
)
from pyracast.plants.sites import submit_site
from tests.support.admin_setup import admin_system, form_fields, submitted_plant
from tests.support.api import verified_admin
from tests.support.domain import NOW, System, make_system
from tests.support.metering import PROVIDER_PLANT, FixtureClient
from tests.support.plant_operations import make_plant, saved_actuals

pytestmark = pytest.mark.django_db(transaction=True)

OTHER_PLANT = EpiasPlant(8, "40X0000000000002", "Other plant", "Other")
SAVED = "EPİAŞ connection saved. Initial production collection is queued."
ALREADY_CONNECTED = "This plant is already connected to this EPİAŞ plant. Nothing changed."


class TwoPlantsClient(FixtureClient):
    def list_plants(self) -> tuple[EpiasPlant, ...]:
        super().list_plants()
        return (PROVIDER_PLANT, OTHER_PLANT)


def connection_input(**changes: Any) -> dict[str, Any]:
    return {
        "action": "epias_connect",
        "epias-provider_plant_id": 7,
        "epias-expected_eic": PROVIDER_PLANT.eic,
        **changes,
    }


def test_a_lowercase_market_code_connects_to_the_verified_epias_plant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    monkeypatch.setattr("pyracast.metering.operations.get_epias_client", FixtureClient)
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(system.region.pk,))
    eic = cast(str, PROVIDER_PLANT.eic)

    response = client.post(url, connection_input(**{"epias-expected_eic": f" {eic.lower()} "}))

    assert response.status_code == 302, response.content
    assert EpiasConnection.objects.get(plant=plant).eic == eic


def test_admin_connects_without_membership_and_disconnects_after_approval_is_withdrawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = FixtureClient()
    monkeypatch.setattr("pyracast.metering.operations.get_epias_client", lambda: provider)
    client, actor = verified_admin()
    assert not Membership.objects.filter(user=actor).exists()
    url = reverse("admin:workspace_plant", args=(system.region.pk,))
    before = client.get(url)
    assert before.status_code == 200
    assert b"Not connected to EP" in before.content
    assert b'id="id_epias-provider_plant_id"' in before.content
    assert b'id="id_epias-expected_eic"' in before.content
    assert provider.calls == 0
    response = client.post(url, connection_input())
    assert response.status_code == 302
    assert response.headers["Location"] == url
    connection = EpiasConnection.objects.get(plant=plant)
    assert connection.enabled
    assert connection.connected_by == actor
    assert connection.provider_plant_id == 7
    assert connection.eic == PROVIDER_PLANT.eic
    assert EpiasCollectionJob.objects.filter(connection=connection, status="pending").count() == 90
    assert PlantEvent.objects.get(plant=plant, action="epias_connected").actor == actor
    page = client.get(url)
    assert b"Connected" in page.content
    assert b"Solar plant" in page.content
    assert b"40X0000000000001" in page.content
    assert "<summary>Change EPİAŞ connection</summary>".encode() in page.content
    assert provider.calls == 1
    system.region.status = "suspended"
    system.region.save(update_fields=("status",))
    page = client.get(url)
    assert page.context["can_connect_epias"] is False
    assert "Disconnect EPİAŞ".encode() in page.content
    response = client.post(url, {"action": "epias_disconnect"})
    assert response.status_code == 302
    disconnected = EpiasConnection.objects.get(pk=connection.pk)
    assert not disconnected.enabled
    assert not EpiasCollectionJob.objects.filter(status__in=("pending", "running")).exists()
    assert PlantEvent.objects.get(plant=plant, action="epias_disconnected").actor == actor
    page = client.get(url)
    assert b"Disconnected" in page.content
    assert "Disconnect EPİAŞ".encode() not in page.content
    assert provider.calls == 1


def test_a_double_submitted_disconnect_reports_it_once(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    monkeypatch.setattr("pyracast.metering.operations.get_epias_client", FixtureClient)
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(system.region.pk,))
    client.post(url, connection_input())
    client.get(url)

    notices = [
        [
            str(notice)
            for notice in client.post(url, {"action": "epias_disconnect"}, follow=True).context[
                "messages"
            ]
        ]
        for _ in range(2)
    ]

    assert notices == [
        ["EPİAŞ connection disconnected. Saved production remains available."],
        ["This plant is not connected to EPİAŞ."],
    ]
    assert PlantEvent.objects.filter(plant=plant, action="epias_disconnected").count() == 1


def test_an_identical_connection_save_reports_that_nothing_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    monkeypatch.setattr("pyracast.metering.operations.get_epias_client", TwoPlantsClient)
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(system.region.pk,))

    def save(**changes: Any) -> list[tuple[int, str]]:
        response = client.post(url, connection_input(**changes), follow=True)
        return [(notice.level, str(notice)) for notice in response.context["messages"]]

    def written() -> tuple[int, list[tuple[int, int]], dict[int, int]]:
        pending = EpiasCollectionJob.objects.filter(status="pending")
        return (
            PlantEvent.objects.filter(plant=plant, action="epias_connected").count(),
            list(
                EpiasConnectionRevision.objects.order_by("revision").values_list(
                    "revision", "provider_plant_id"
                )
            ),
            {
                revision: pending.filter(connection_revision=revision).count()
                for revision in pending.values_list("connection_revision", flat=True).distinct()
            },
        )

    assert save() == [(messages.SUCCESS, SAVED)]
    first = written()
    assert first == (1, [(1, PROVIDER_PLANT.id)], {1: 90})
    jobs = set(EpiasCollectionJob.objects.values_list("pk", "status"))

    assert save() == [(messages.INFO, ALREADY_CONNECTED)]
    assert written() == first
    assert set(EpiasCollectionJob.objects.values_list("pk", "status")) == jobs

    assert save(
        **{"epias-provider_plant_id": OTHER_PLANT.id, "epias-expected_eic": OTHER_PLANT.eic}
    ) == [(messages.SUCCESS, SAVED)]
    assert written() == (2, [(1, PROVIDER_PLANT.id), (2, OTHER_PLANT.id)], {2: 90})


@pytest.mark.parametrize(
    "changes",
    [
        {"epias-provider_plant_id": 0},
        {"epias-provider_plant_id": "not-an-id"},
        {"epias-expected_eic": "short"},
        {"epias-expected_eic": "40X000000000000!"},
    ],
)
def test_invalid_epias_fields_never_reach_provider(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, object]
) -> None:
    system, _ = make_plant(monkeypatch)
    provider = FixtureClient()
    monkeypatch.setattr("pyracast.metering.operations.get_epias_client", lambda: provider)
    client, _ = verified_admin()
    data = connection_input(**changes)
    response = client.post(reverse("admin:workspace_plant", args=(system.region.pk,)), data)
    assert response.status_code == 400
    assert response.context["epias_form"].errors
    for field, value in data.items():
        assert response.context["epias_form"].data[field] == str(value)
    assert not response.context["action_form"].is_bound
    assert provider.calls == 0
    assert not EpiasConnection.objects.exists()
    assert not EpiasCollectionJob.objects.exists()


@pytest.mark.parametrize(
    "error", ["provider", "credentials", "rejected", "mismatch", "configuration", "missing"]
)
def test_connection_errors_are_safe_and_preserve_input(
    monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    system, _ = make_plant(monkeypatch)
    provider_detail = "private-password-and-provider-response"
    raised = {
        "credentials": EpiasCredentialsError(CREDENTIALS_MISSING),
        "rejected": EpiasCredentialsError(CREDENTIALS_REJECTED),
    }

    def unavailable() -> None:
        raise raised.get(error, EpiasError(provider_detail))

    provider = FixtureClient(
        unavailable if error in {"provider", "credentials", "rejected"} else lambda: None
    )
    monkeypatch.setattr("pyracast.metering.operations.get_epias_client", lambda: provider)
    if error == "missing":

        def removed_plant(*args: object, **kwargs: object) -> None:
            raise Plant.DoesNotExist(provider_detail)

        monkeypatch.setattr("pyracast.platform_admin.plant_review.connect_epias", removed_plant)
    if error == "configuration":
        system.region.status = "suspended"
        system.region.save(update_fields=("status",))
    data = connection_input(**{"epias-provider_plant_id": 99})
    client, _ = verified_admin()
    response = client.post(reverse("admin:workspace_plant", args=(system.region.pk,)), data)
    assert response.status_code == 400
    for field, value in data.items():
        assert response.context["epias_form"].data[field] == str(value)
    expected = {
        "provider": "EPİAŞ is currently unavailable",
        "credentials": "EPİAŞ service credentials are unavailable",
        "rejected": "EPİAŞ service credentials are unavailable",
        "mismatch": "plant ID and EIC did not match",
        "configuration": "technical details are unavailable or changed",
        "missing": "technical details are unavailable or changed",
    }
    assert expected[error].encode() in response.content
    assert provider_detail.encode() not in response.content
    assert not EpiasConnection.objects.exists()
    assert not EpiasCollectionJob.objects.exists()
    assert provider.calls == (0 if error in {"configuration", "missing"} else 1)


@pytest.mark.parametrize("action", ["epias_connect", "epias_disconnect"])
@pytest.mark.parametrize(
    "identity",
    ["anonymous", "member", "staff", "unverified_admin", "inactive", "revoked_mfa"],
)
def test_connection_mutations_require_live_verified_admin(
    monkeypatch: pytest.MonkeyPatch, action: str, identity: str
) -> None:
    system, plant = make_plant(monkeypatch)
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=8,
        eic="40X0000000000002",
        name="Saved plant",
        connected_by=system.admin,
    )
    provider = FixtureClient()
    monkeypatch.setattr("pyracast.metering.operations.get_epias_client", lambda: provider)
    client = Client()
    if identity in {"inactive", "revoked_mfa"}:
        client, actor = verified_admin()
        if identity == "inactive":
            actor.is_active = False
            actor.save(update_fields=("is_active",))
        else:
            Authenticator.objects.filter(user=actor).delete()
    elif identity == "member":
        client.force_login(system.member)
    elif identity != "anonymous":
        actor = User.objects.create_user(
            username=identity, is_staff=True, is_superuser=identity == "unverified_admin"
        )
        client.force_login(actor)
    response = client.post(
        reverse("admin:workspace_plant", args=(system.region.pk,)),
        connection_input(action=action),
    )
    assert response.status_code == 302
    assert provider.calls == 0
    connection.refresh_from_db()
    assert connection.enabled
    assert connection.provider_plant_id == 8
    assert connection.eic == "40X0000000000002"
    assert not PlantEvent.objects.filter(action__startswith="epias_").exists()


@pytest.mark.parametrize("action", ["epias_connect", "epias_disconnect"])
def test_connection_mutations_enforce_csrf(monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    system, plant = make_plant(monkeypatch)
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=8,
        eic="40X0000000000002",
        name="Saved plant",
        connected_by=system.admin,
    )
    provider = FixtureClient()
    monkeypatch.setattr("pyracast.metering.operations.get_epias_client", lambda: provider)
    client, _ = verified_admin(enforce_csrf_checks=True)
    response = client.post(
        reverse("admin:workspace_plant", args=(system.region.pk,)),
        connection_input(action=action),
    )
    assert response.status_code == 403
    assert provider.calls == 0
    connection.refresh_from_db()
    assert connection.enabled
    assert connection.provider_plant_id == 8
    assert not PlantEvent.objects.filter(action__startswith="epias_").exists()


def test_pending_or_missing_plant_disables_connection_without_provider_io() -> None:
    system = admin_system()
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(system.region.pk,))
    page = client.get(url)
    assert page.context["can_connect_epias"] is False
    assert client.post(url, connection_input()).status_code == 400
    submitted_plant(system)
    page = client.get(url)
    assert page.context["can_connect_epias"] is False
    assert b"before connecting" in page.content
    assert client.post(url, connection_input()).status_code == 400
    assert not EpiasConnection.objects.exists()
    assert client.put(url).status_code == 405


CONSOLE_EIC = "40X0000000000001"
LONG_DIRECTORY_NAME = "Northern Ridge Solar Production and Grid Connection Station " * 4
PRODUCTION_ACTIONS = ("epias_connect", "epias_reconnect", "epias_retry")


def _console_plant(
    monkeypatch: pytest.MonkeyPatch, *, approved: bool, eic: str
) -> tuple[System, Plant]:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system(approved=approved)
    start = NOW.date() - timedelta(days=2)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=start, mounting_type="fixed", name="Array", eic=eic),
        Values(100, 130, start),
    )
    return system, plant


def _production_controls(html: str) -> list[str]:
    return [
        action for action in findall(r'value="(epias_\w+)"', html) if action in PRODUCTION_ACTIONS
    ]


def _lookup_for(plant: Plant) -> Any:
    return apps.get_model("metering", "EicLookup").objects.get(
        plant=plant, parameters_revision=plant.parameters_revision
    )


@pytest.mark.parametrize("site_bound", [False, True], ids=["site-free", "provider-site"])
@pytest.mark.parametrize(
    ("outcome", "message"),
    [
        ("blank", "Not connected"),
        ("pending", "Checking EIC"),
        ("matched", f"EIC matched: {LONG_DIRECTORY_NAME.strip()}"),
        ("not_found", "EIC not found"),
        ("ambiguous", "EIC matches several plants"),
        ("failed", "EIC check failed"),
    ],
)
def test_both_approval_forms_show_current_eic_without_controlling_approval(
    monkeypatch: pytest.MonkeyPatch, site_bound: bool, outcome: str, message: str
) -> None:
    system, plant = _console_plant(
        monkeypatch, approved=False, eic="" if outcome == "blank" else CONSOLE_EIC
    )
    if site_bound:
        SiteBinding.objects.filter(pk=system.binding.pk).update(
            validated_at=NOW,
            validated_credential_revision=system.account.credential_revision,
        )
    else:
        system.binding.delete()
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    provider = FixtureClient(lambda: pytest.fail("Review and approval must not read directories."))
    monkeypatch.setattr("pyracast.metering.operations.get_epias_client", lambda: provider)

    first = client.get(url)
    assert first.status_code == 200, first.content
    assert b"Production data" in first.content
    lookup = None
    if outcome != "blank":
        lookup = _lookup_for(plant)
        if outcome != "pending":
            lookup.outcome = outcome
            lookup.looked_up_at = NOW
            if outcome == "matched":
                lookup.provider_plant_id = PROVIDER_PLANT.id
                lookup.epias_name = LONG_DIRECTORY_NAME.strip()
            elif outcome == "ambiguous":
                lookup.candidates = [
                    {"directory": "realtime", "id": item.id, "name": item.name}
                    for item in (PROVIDER_PLANT, OTHER_PLANT)
                ]
            lookup.save()

    page = client.get(url)
    assert page.status_code == 200, page.content
    assert page.content.count(b'value="approve"') == 1
    html = unescape(page.content.decode())
    assert html.count(message) == (1 if outcome == "blank" else 2)
    assert _production_controls(html) == (["epias_retry"] if outcome == "failed" else [])
    assert not EpiasCollectionJob.objects.filter(plant=plant).exists()
    fields = form_fields(page.content, "approve")
    assert form_fields(client.get(url).content, "approve") == fields
    stale = client.post(url, fields | {"action": "approve", "expected_revision": "99"})
    assert stale.status_code == 400, stale.content
    response = client.post(url, fields | {"action": "approve"})
    assert response.status_code == 302, response.content
    system.region.refresh_from_db()
    assert system.region.status == "approved"
    if lookup is not None:
        refreshed = _lookup_for(plant)
        assert (refreshed.pk, refreshed.outcome) == (lookup.pk, outcome)
    assert provider.calls == 0


@pytest.mark.parametrize("reconnect", [False, True], ids=["connect", "legacy-reconnect"])
def test_console_submits_verification_before_any_directory_work(
    monkeypatch: pytest.MonkeyPatch, reconnect: bool
) -> None:
    _, plant = _console_plant(monkeypatch, approved=True, eic="" if reconnect else CONSOLE_EIC)
    client, operator = verified_admin()
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    provider = FixtureClient()
    monkeypatch.setattr("pyracast.metering.operations.get_epias_client", lambda: provider)
    connection = None
    if reconnect:
        connection = EpiasConnection.objects.create(
            plant=plant,
            provider_plant_id=PROVIDER_PLANT.id,
            eic=CONSOLE_EIC,
            name=PROVIDER_PLANT.name,
            enabled=False,
            connected_by=operator,
        )
        action = "epias_reconnect"
    else:
        action = "epias_connect"

    page = client.get(url)
    assert b"Production data" in page.content
    if not reconnect:
        lookup = _lookup_for(plant)
        lookup.outcome = "not_found"
        lookup.looked_up_at = NOW
        lookup.save()
        page = client.get(url)
        assert b"EIC not found" in page.content
    assert _production_controls(page.content.decode()) == [action]
    fields = form_fields(page.content, action)
    assert fields["epias-parameters_revision"] == str(plant.parameters_revision)
    if not reconnect:
        fields.update(
            {"epias-provider_plant_id": str(PROVIDER_PLANT.id), "epias-expected_eic": CONSOLE_EIC}
        )
    payload = fields | {"action": action}

    response = client.post(url, payload)
    assert response.status_code == 302 and response.headers["Location"] == url
    assert provider.calls == 0
    assert not EpiasConnection.objects.filter(plant=plant, enabled=True).exists()
    assert not EpiasCollectionJob.objects.filter(plant=plant).exists()
    pending = client.get(url)
    assert pending.content.count(b"Checking EIC") == 1
    assert not _production_controls(pending.content.decode())

    broker = StubBroker()
    actors = register_actors(broker)
    lookup_module = import_module("pyracast.metering.lookup")
    monkeypatch.setattr(lookup_module, "get_epias_client", lambda: provider)
    result = dict(dispatcher.phases(actors, NOW))["metering"]()
    assert result.error == ""
    [message] = [
        message
        for data in broker.queues["epias"].queue
        if (message := Message.decode(data)).actor_name == "look_up_eic"
    ]
    actors["look_up_eic"](*message.args)
    assert provider.calls == 1
    enabled = EpiasConnection.objects.get(plant=plant, enabled=True)
    assert enabled.connected_by == operator
    assert enabled.provider_plant_id == PROVIDER_PLANT.id
    if connection is not None:
        assert connection.pk == enabled.pk
    completed = client.get(url)
    assert b"Waiting for production readings" in completed.content
    assert b"Checking EIC" not in completed.content
    assert not _production_controls(completed.content.decode())
    stale = client.post(url, payload)
    assert stale.status_code in {400, 409}, stale.content
    assert provider.calls == 1


def test_console_retry_returns_to_checking_without_reading_the_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = _console_plant(monkeypatch, approved=True, eic=CONSOLE_EIC)
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    page = client.get(url)
    assert b"Production data" in page.content
    lookup = _lookup_for(plant)
    lookup.outcome = "failed"
    lookup.attempts = 6
    lookup.looked_up_at = NOW
    lookup.save()
    provider = FixtureClient(lambda: pytest.fail("Retry must submit without a directory request."))
    monkeypatch.setattr("pyracast.metering.operations.get_epias_client", lambda: provider)
    action = "epias_retry"
    page = client.get(url)
    assert b"EIC check failed" in page.content
    assert _production_controls(page.content.decode()) == [action]
    fields = form_fields(page.content, action) | {"action": action}

    response = client.post(url, fields)
    assert (response.status_code, response.headers["Location"]) == (302, url)
    pending = _lookup_for(plant)
    assert (pending.pk, pending.outcome) == (lookup.pk, "pending")
    page = client.get(url)
    assert page.content.count(b"Checking EIC") == 1
    assert not _production_controls(page.content.decode())
    response = client.post(url, fields)
    assert response.status_code in {302, 400, 409}, response.content
    after_repeat = _lookup_for(plant)
    assert (after_repeat.pk, after_repeat.available_at, after_repeat.outcome) == (
        pending.pk,
        pending.available_at,
        "pending",
    )
    assert provider.calls == 0


def test_console_counts_distinct_current_file_days_from_both_import_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    assert plant.current_configuration_id is not None
    scope = (Member(system.member), system.tenant.pk, plant.region_id, plant.pk)
    hour = timedelta(hours=1)
    first = NOW - timedelta(days=2)
    second = first + timedelta(days=1)
    zone = ZoneInfo(system.binding.timezone)
    saved_actuals(system, first.astimezone(zone).date())
    saved_actuals(system, second.astimezone(zone).date())
    import_observations(
        *scope,
        configuration_id=plant.current_configuration_id,
        unit="MWh",
        observations=[
            ObservationInput(first, first + hour, 0, source="Imported meter"),
            ObservationInput(first + hour, first + 2 * hour, 1, source="Imported meter"),
        ],
    )
    change_production(
        *scope,
        configuration_id=plant.current_configuration_id,
        unit="MWh",
        changes=[ProductionChange(second, second + hour, None, "set", 1, source="CSV import")],
    )
    page = client.get(url)
    assert page.status_code == 200, page.content
    assert b"1 day from file" in page.content
    assert b"2 days from file" not in page.content

    change_production(
        *scope,
        configuration_id=plant.current_configuration_id,
        unit="MWh",
        changes=[ProductionChange(second + hour, second + 2 * hour, None, "set", 0)],
        audit=AuditContext(origin="csv_import", file_name="readings.csv", file_sha256="a" * 64),
    )
    english = client.get(url)
    assert english.content.count(b"2 days from file") == 1
    turkish = client.get(url, headers={"Accept-Language": "tr"})
    assert "Dosyadan 2 gün" in turkish.content.decode()


@pytest.mark.parametrize("owner_connected", [True, False], ids=["owned", "also-declared"])
def test_console_links_the_other_eic_claimant_and_limits_recovery(
    monkeypatch: pytest.MonkeyPatch, owner_connected: bool
) -> None:
    system, plant = _console_plant(monkeypatch, approved=True, eic=CONSOLE_EIC)
    client, operator = verified_admin()
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    assert b"Production data" in client.get(url).content
    start = NOW.date() - timedelta(days=2)
    other_region = submit_site(
        Member(system.member),
        system.tenant.pk,
        PlantParameters(
            production_start=start, mounting_type="fixed", name="Other array", eic=CONSOLE_EIC
        ),
        Values(100, 130, start),
        latitude=41,
        longitude=29,
    )
    approve_region(operator, other_region.pk, None, NOW)
    other = Plant.objects.get(region=other_region)
    for claimant in (plant, other):
        lookup = _lookup_for(claimant)
        lookup.outcome = "matched"
        lookup.provider_plant_id = PROVIDER_PLANT.id
        lookup.epias_name = PROVIDER_PLANT.name
        lookup.looked_up_at = NOW
        lookup.save()
    if owner_connected:
        EpiasConnection.objects.create(
            plant=other,
            provider_plant_id=PROVIDER_PLANT.id,
            eic=CONSOLE_EIC,
            name=PROVIDER_PLANT.name,
            connected_by=operator,
        )
    html = unescape(client.get(url).content.decode())
    other_url = reverse("admin:workspace_plant", args=(other_region.pk,))
    assert f'href="{other_url}">Other array</a>' in html
    if owner_connected:
        assert "EIC connected to another plant:" in html
        assert not _production_controls(html)
    else:
        assert "EIC also declared for" in html
        assert _production_controls(html) == ["epias_connect"]


def test_console_reviews_conflicting_verified_identity_without_changing_the_feed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = _console_plant(monkeypatch, approved=True, eic=CONSOLE_EIC)
    client, operator = verified_admin()
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    assert b"Production data" in client.get(url).content
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=716,
        eic=CONSOLE_EIC,
        name=PROVIDER_PLANT.name,
        connected_by=operator,
    )
    lookup = _lookup_for(plant)
    lookup.outcome = "matched"
    lookup.provider_plant_id = 916
    lookup.epias_name = OTHER_PLANT.name
    lookup.looked_up_at = NOW
    lookup.save()

    page = client.get(url)
    html = unescape(page.content.decode())
    assert "Connected · Review EIC match" in html
    assert "716" in html and "916" in html
    assert _production_controls(html) == ["epias_connect"]
    connection.refresh_from_db()
    assert connection.enabled and connection.provider_plant_id == 716
    assert not EpiasCollectionJob.objects.filter(plant=plant).exists()
