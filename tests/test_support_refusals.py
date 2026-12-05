import json
from datetime import timedelta
from typing import Any

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.models import Membership, OutboundMail, Tenant, WorkspaceInvitation
from pyracast.change_requests.models import ChangeRequest
from pyracast.incidents.models import PlantIncident
from pyracast.notifications.models import NotificationDelivery, ReminderRecipient, ReminderSchedule
from pyracast.plants.models import Plant, ProductionObservation
from pyracast.plants.operations import PlantParameters, create_plant
from pyracast.regions.operations import submit_region
from tests.support.api import verified_admin
from tests.support.domain import make_system
from tests.support.support_visits import open_path, operator_in_visit, reads, support_headers

pytestmark = pytest.mark.django_db(transaction=True)


def state() -> dict[str, list[dict[str, Any]]]:
    return {
        model._meta.label: list(model.objects.order_by("pk").values())
        for model in (
            Membership,
            OutboundMail,
            WorkspaceInvitation,
            ChangeRequest,
            PlantIncident,
            NotificationDelivery,
            ReminderRecipient,
            ReminderSchedule,
            Plant,
            ProductionObservation,
        )
    }


def test_a_visit_refuses_writes_and_closed_reads_without_changing_customer_data(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system = make_system()
    plant = create_plant(
        system.member,
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Plant", dc_capacity_mw=10),
    )
    client, operator = verified_admin()
    client.post(open_path(system.tenant), {"reason": "Guard the workspace"})
    session = client.get("/api/session/").json()
    visit = session.get("support") or {}
    headers = {
        "X-Session-Tag": session["session_tag"],
        "X-Support-Visit": str(visit.get("visit_id", 1)),
    }
    tenant_url = f"/api/tenants/{system.tenant.pk}/"
    region_url = f"{tenant_url}regions/{system.region.pk}/"
    plant_url = f"{region_url}plants/{plant.pk}/"
    start = timezone.now().replace(minute=0, second=0, microsecond=0)
    finish = start + timedelta(hours=1)
    location = {"name": "New site", "latitude": 40, "longitude": 29, "timezone": "Europe/Istanbul"}
    actions = (
        (
            "PUT",
            plant_url,
            {
                "name": "Changed plant",
                "dc_capacity_mw": 11,
                "expected_revision": plant.parameters_revision,
            },
        ),
        (
            "POST",
            plant_url + "outages/",
            {
                "kind": "planned",
                "title": "Downtime",
                "starts_at": start.isoformat(),
                "ends_at": finish.isoformat(),
                "remaining_capacity_mw": 0,
            },
        ),
        (
            "PUT",
            region_url + "reminders/",
            {"enabled": False, "times": ["10:00"], "language": "en", "expected_revision": 1},
        ),
        ("POST", tenant_url + "invitations/", {"email": "invitee@example.test"}),
        ("DELETE", tenant_url + f"members/{operator.pk}/", {}),
        ("POST", tenant_url + "change-requests/seen/", {}),
        (
            "POST",
            plant_url + "production/changes/",
            {
                "changes": [
                    {"starts_at": start.isoformat(), "energy_mwh": 1, "expected_revision_id": None}
                ],
            },
        ),
        ("POST", tenant_url + "sites/", {**location, "dc_capacity_mw": 10}),
        ("GET", plant_url + "performance/export/", {}),
        ("GET", plant_url + "days/", {}),
        ("GET", region_url + "reminders/", {}),
        ("GET", region_url + "location-change-requests/", {}),
    )
    before = state()
    for method, url, data in actions:
        response = client.generic(
            method, url, json.dumps(data), content_type="application/json", headers=headers
        )
        assert (response.status_code, response.json()["code"]) == (403, "permission_denied"), (
            method,
            url,
        )
    assert state() == before
    assert not reads().objects.exists()
    refused = [
        json.loads(record.message)
        for record in pyracast_logs.records
        if '"authorization_denied"' in record.message
    ]
    assert all(line["reason"] == "permission_denied" for line in refused)
    assert len(refused) == len({line["view"] for line in refused}) == len(actions) - 1


def test_looking_records_each_screen_and_plant_once_without_customer_side_effects(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system = make_system()
    plant = create_plant(
        system.member,
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Plant", dc_capacity_mw=10),
    )
    member = Client()
    member.force_login(system.member)
    base = f"/api/tenants/{system.tenant.pk}/"
    before_customer = [member.get(path).json() for path in ("/api/tenants/", base + "members/")]
    before = state()
    client, visit = operator_in_visit(system.tenant)
    entered = visit.user.last_login
    headers = support_headers(client, visit)
    site = f"{base}regions/{system.region.pk}/plants/{plant.pk}/"
    sites = base + "sites/"
    forecast = site + f"forecast/?date={timezone.localdate()}"
    comparison = site + "performance/"
    assert client.head(forecast, headers=headers).status_code == 200
    assert not reads().objects.exists()
    other = Tenant.objects.create(name="Foreign workspace")
    Membership.objects.create(tenant=other, user=system.member, role="admin")
    foreign = submit_region(
        system.member,
        other.pk,
        name="Foreign plant",
        latitude=40,
        longitude=29,
        timezone="Europe/Istanbul",
    )
    assert (
        client.get(
            forecast.replace(f"/regions/{system.region.pk}/", f"/regions/{foreign.pk}/"),
            headers=headers,
        ).status_code
        == 404
    )
    assert not reads().objects.exists()
    before["accounts.Membership"] = state()["accounts.Membership"]
    for _ in range(2):
        with CaptureQueriesContext(connection) as queries:
            response = client.get(sites, headers=headers)
        assert response.status_code == 200
        assert all(row["reminder"] is None for row in response.json()["results"])
        assert not any("reminder" in query["sql"] for query in queries.captured_queries)
        assert client.get(forecast, headers=headers).status_code == 200
        assert client.get(comparison, headers=headers).status_code == 200
    expected = {
        ("portfolio", None),
        ("forecast", system.region.pk),
        ("comparison", system.region.pk),
    }
    assert set(reads().objects.filter(visit=visit).values_list("screen", "site_id")) == expected
    assert reads().objects.count() == 3
    lines = [
        json.loads(record.message)
        for record in pyracast_logs.records
        if '"support_read"' in record.message
    ]
    assert len(lines) == 3
    assert {(line["view"], line.get("site_id")) for line in lines} == expected
    assert all(
        line["target_id"] == visit.pk and line["tenant_id"] == system.tenant.pk for line in lines
    )
    assert [
        member.get(path).json() for path in ("/api/tenants/", base + "members/")
    ] == before_customer
    visit.user.refresh_from_db()
    assert visit.user.last_login == entered
    assert state() == before


def test_a_read_that_cannot_be_recorded_does_not_return_the_figures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = make_system().tenant
    client, visit = operator_in_visit(tenant)
    client.raise_request_exception = False

    def unavailable(_request: object) -> None:
        raise RuntimeError("Recording unavailable")

    monkeypatch.setattr("pyracast.accounts.support.record_read", unavailable)
    response = client.get(
        f"/api/tenants/{tenant.pk}/sites/", headers=support_headers(client, visit)
    )
    assert response.status_code == 500
    assert tenant.name.encode() not in response.content
    assert b'"results"' not in response.content
    assert not reads().objects.exists()
