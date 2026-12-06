import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.http import HttpRequest
from django.test import Client
from django.utils import timezone

from pyracast.accounts import support
from pyracast.accounts.invitations import (
    accept_workspace_invitation,
    invitation_digest,
    invite_workspace_member,
)
from pyracast.accounts.models import Membership, SupportClosing, SupportVisit, Tenant, WorkspaceRole
from pyracast.accounts.session_tag import TAG
from pyracast.db import read_snapshot
from pyracast.plants.capacity import Values
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from tests.support.api import verified_admin
from tests.support.domain import make_system, plant_today
from tests.support.step_up import with_proof
from tests.support.support_visits import (
    open_path,
    operator_in_visit,
    operator_session,
    reads,
    support_headers,
)

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
END = "/api/session/support/end/"


def session_support(client: Client) -> Any:
    return client.get("/api/session/").json()["support"]


def end(client: Client, headers: dict[str, str]) -> Any:
    return client.post(END, {}, content_type="application/json", headers=headers)


def outcome(response: Any) -> tuple[int, str | None]:
    return response.status_code, response.json()["code"] if response.status_code >= 400 else None


def assert_closed(
    visit: SupportVisit,
    closing: str,
    logs: pytest.LogCaptureFixture,
    *,
    client_ip: str | None = None,
) -> None:
    visit.refresh_from_db()
    assert visit.closing == closing
    assert visit.closed_at is not None
    matches = [
        json.loads(record.message)
        for record in logs.records
        if '"support_closed"' in record.message
    ]
    assert [(line["target_id"], line["reason"]) for line in matches] == [(visit.pk, closing)]
    if client_ip is not None:
        assert matches[0]["client_ip"] == client_ip


def test_the_session_read_carries_only_its_own_current_visit() -> None:
    client, operator = verified_admin()
    assert session_support(client) is None
    tenant = make_system().tenant
    assert client.post(open_path(tenant), {"reason": "Ticket 12"}).status_code == 303
    answer = session_support(client)
    assert answer["tenant_id"] == tenant.pk
    assert answer["workspace"] == tenant.name
    assert set(answer) == {"visit_id", "tenant_id", "workspace", "ends_at"}
    assert session_support(operator_session(operator)) is None
    User.objects.filter(pk=operator.pk).update(is_superuser=False)
    assert session_support(client) is None


def test_support_reads_require_both_headers_and_the_session_and_workspace_of_entry() -> None:
    system = make_system()
    plant = create_plant(
        system.member,
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Plant", production_start=plant_today(), mounting_type="fixed"),
        Values(10, 10),
    )
    client, visit = operator_in_visit(system.tenant)
    base = f"/api/tenants/{system.tenant.pk}/"
    child = f"{base}regions/{system.region.pk}/plants/{plant.pk}/"
    sites = base + "sites/"
    forecast = child + f"forecast/?date={timezone.localdate()}"
    headers = support_headers(client, visit)
    assert outcome(client.get(sites)) == (403, "membership_required")
    assert outcome(client.get(sites, headers={"X-Support-Visit": str(visit.pk)})) == (
        403,
        "support_ended",
    )
    for invalid in ("", "12345678901234567890", "²", "1x", str(visit.pk + 1)):
        assert outcome(client.get(sites, headers=headers | {"X-Support-Visit": invalid})) == (
            403,
            "support_ended",
        )
    second = operator_session(visit.user)
    assert outcome(second.get(sites, headers=support_headers(second, visit))) == (
        403,
        "support_ended",
    )
    other = Tenant.objects.create(name="Another workspace")
    assert outcome(client.get(f"/api/tenants/{other.pk}/sites/", headers=headers)) == (
        403,
        "support_ended",
    )
    visit.refresh_from_db()
    assert visit.closed_at is None
    for url in (sites, forecast, child + "performance/"):
        assert outcome(client.get(url, headers=headers)) == (200, None)
    assert outcome(client.get(base + "members/", headers=headers)) == (200, None)
    assert outcome(client.get(sites, headers=headers)) == (200, None)
    assert reads().objects.filter(visit=visit, screen="portfolio").count() == 1


@pytest.mark.parametrize(
    ("boundary", "code"), [("membership", "membership_required"), ("visit", "support_ended")]
)
def test_forecast_checks_access_again_inside_its_snapshot(
    boundary: str,
    code: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system()
    plant = create_plant(
        system.member,
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Plant", production_start=plant_today(), mounting_type="fixed"),
        Values(10, 10),
    )
    url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"
        f"forecast/?date={timezone.localdate()}"
    )
    client, visit = operator_in_visit(system.tenant)
    if boundary == "membership":
        client = Client()
        client.force_login(system.member)
        assert client.get(url).status_code == 200
    headers = support_headers(client, visit) if boundary == "visit" else {}

    @contextmanager
    def changed_snapshot() -> Iterator[None]:
        if boundary == "membership":
            Membership.objects.filter(user=system.member, tenant=system.tenant).delete()
        else:
            support.close(visit, SupportClosing.LEFT)
        with read_snapshot():
            yield

    monkeypatch.setattr("pyracast.plants.history.read_snapshot", changed_snapshot)
    assert outcome(client.get(url, headers=headers)) == (403, code)
    assert not reads().objects.exists()


@pytest.mark.parametrize(
    ("change", "status", "code", "closing"),
    [
        ("closed", 403, "support_ended", SupportClosing.LEFT),
        ("expired", 403, "support_ended", SupportClosing.EXPIRED),
        ("revoked", 403, "support_ended", SupportClosing.REVOKED),
        ("recording failed", 500, "server_error", ""),
    ],
)
def test_portfolio_withholds_data_that_can_no_longer_be_recorded(
    change: str,
    status: int,
    code: str,
    closing: str,
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    tenant = Tenant.objects.create(name="Customer workspace")
    client, visit = operator_in_visit(tenant)
    record_read = support.record_read

    def change_before_recording(request: HttpRequest) -> bool:
        match change:
            case "closed":
                support.close(visit, SupportClosing.LEFT)
            case "expired":
                monkeypatch.setattr(timezone, "now", lambda: visit.ends_at)
            case "revoked":
                Authenticator.objects.filter(user=visit.user).delete()
            case "recording failed":
                raise RuntimeError("Recording unavailable")
        return record_read(request)

    monkeypatch.setattr(support, "record_read", change_before_recording)
    response = client.get(
        f"/api/tenants/{tenant.pk}/sites/", headers=support_headers(client, visit)
    )
    assert outcome(response) == (status, code)
    assert b'"results"' not in response.content
    assert not reads().objects.exists()
    if closing:
        assert_closed(visit, closing, pyracast_logs)
    else:
        visit.refresh_from_db()
        assert visit.closed_at is None


@pytest.mark.parametrize("trigger", ["deadline", "staff", "authenticator"])
def test_a_visit_stops_when_its_deadline_or_authority_is_lost(
    trigger: str,
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    tenant = make_system().tenant
    client, visit = operator_in_visit(tenant)
    if trigger == "deadline":
        monkeypatch.setattr(timezone, "now", lambda: visit.ends_at)
    elif trigger == "staff":
        User.objects.filter(pk=visit.user_id).update(is_staff=False)
    else:
        Authenticator.objects.filter(user_id=visit.user_id).delete()
    assert session_support(client) is None
    visit.refresh_from_db()
    assert visit.closed_at is None
    url = f"/api/tenants/{tenant.pk}/sites/"
    assert outcome(client.get(url, headers=support_headers(client, visit))) == (
        403,
        "support_ended",
    )
    assert_closed(visit, "expired" if trigger == "deadline" else "revoked", pyracast_logs)
    if trigger == "deadline":
        assert visit.closed_at == visit.ends_at


def test_a_former_operator_joins_as_a_viewer_and_the_old_visit_is_revoked(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system = make_system()
    client, visit = operator_in_visit(system.tenant)
    User.objects.filter(pk=visit.user_id).update(is_staff=False, is_superuser=False)
    address = "operator@example.test"
    EmailAddress.objects.create(user=visit.user, email=address, verified=True)
    invitation = invite_workspace_member(system.member, system.tenant.pk, address)
    invitation.token_hash = invitation_digest("test-acceptance")
    invitation.save(update_fields=["token_hash"])
    assert accept_workspace_invitation(visit.user, "test-acceptance").role == WorkspaceRole.VIEWER

    assert session_support(client) is None
    url = f"/api/tenants/{system.tenant.pk}/sites/"
    assert outcome(client.get(url, headers=support_headers(client, visit))) == (
        403,
        "support_ended",
    )
    assert_closed(visit, "revoked", pyracast_logs)
    assert client.get(url).status_code == 200
    assert outcome(client.get(f"/api/tenants/{system.tenant.pk}/members/")) == (
        403,
        "workspace_admin_required",
    )


def test_a_visit_cannot_close_as_joined() -> None:
    tenant = Tenant.objects.create(name="Customer workspace")
    _, visit = operator_in_visit(tenant)
    with (
        pytest.raises(IntegrityError, match="supportvisit_closing_reason_chk"),
        transaction.atomic(),
    ):
        SupportVisit.objects.filter(pk=visit.pk).update(
            closing="joined", closed_at=visit.started_at
        )
    visit.refresh_from_db()
    assert visit.closing is None


def test_leave_is_an_account_post() -> None:
    client, _ = verified_admin()
    response = end(client, {"X-Session-Tag": client.session[TAG], "X-Support-Visit": "500"})
    assert response.status_code == 204


def test_leave_is_csrf_protected_idempotent_and_needs_no_confirmation(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    tenant = make_system().tenant
    client, visit = operator_in_visit(tenant)
    client.handler.enforce_csrf_checks = True
    answer = client.get("/api/session/").json()
    headers = support_headers(client, visit)
    assert outcome(end(client, headers)) == (403, "csrf_failed")
    factor = Authenticator.objects.get(user_id=visit.user_id)
    with_proof(
        client, visit.user, "mfa", age=301, reauthenticated=True, type=factor.type, id=factor.pk
    )
    headers["X-CSRFToken"] = answer["csrf_token"]
    assert (
        client.post(
            END, {}, content_type="application/json", headers=headers, REMOTE_ADDR="192.0.2.41"
        ).status_code
        == 204
    )
    assert end(client, headers).status_code == 204
    assert session_support(client) is None
    assert_closed(visit, "left", pyracast_logs, client_ip="192.0.2.41")


def test_leaving_a_replaced_visit_does_not_close_the_current_visit() -> None:
    tenant = make_system().tenant
    client, visit = operator_in_visit(tenant)
    other = Tenant.objects.create(name="Another workspace")
    assert client.post(open_path(other), {"reason": "Second"}).status_code == 303
    assert end(client, support_headers(client, visit)).status_code == 204
    assert session_support(client)["tenant_id"] == other.pk


@pytest.mark.parametrize(
    ("action", "late"), [("leave", True), ("sign out", False), ("sign out", True)]
)
def test_sign_out_and_a_late_exit_record_the_end_once(
    action: str,
    late: bool,
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    tenant = make_system().tenant
    client, visit = operator_in_visit(tenant)
    if late:
        monkeypatch.setattr(timezone, "now", lambda: visit.ends_at + timedelta(seconds=1))
    if action == "leave":
        assert end(client, support_headers(client, visit)).status_code == 204
    else:
        assert client.post("/admin/logout/", REMOTE_ADDR="192.0.2.42").status_code == 302
    assert_closed(
        visit,
        "expired" if late else "signed_out",
        pyracast_logs,
        client_ip="192.0.2.42" if action == "sign out" else None,
    )
    if late:
        assert visit.closed_at == visit.ends_at


@pytest.mark.parametrize("signed_in", [False, True], ids=["anonymous", "without-session-tag"])
def test_sign_out_without_a_bound_session_leaves_the_visit_open(
    signed_in: bool,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    tenant = Tenant.objects.create(name="Customer workspace")
    operator_client, visit = operator_in_visit(tenant)
    client = operator_client if signed_in else Client()
    if signed_in:
        session = client.session
        del session[TAG]
        session.save()

    response = client.post("/admin/logout/")

    assert (response.status_code, response["Location"]) == (302, "/app/")
    assert client.get("/api/session/").json()["user"] is None
    visit.refresh_from_db()
    assert visit.closed_at is None
    assert not any('"support_closed"' in record.message for record in pyracast_logs.records)
