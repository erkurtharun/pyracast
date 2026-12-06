import json
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from html import unescape
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from allauth.account.utils import user_pk_to_url_str
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from django.contrib.auth.models import User
from django.db import transaction
from django.http import HttpRequest
from django.test import Client, RequestFactory
from django.urls import reverse
from fido2.utils import websafe_encode
from fido2.webauthn import AuthenticatorData

from pyracast.accounts import operator_passkeys, passkey_ceremony, passkey_views, security, support
from pyracast.accounts.adapters import AccountAdapter
from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    OutboundMailKind,
    SupportVisit,
    Tenant,
    WorkspaceRole,
)
from pyracast.accounts.processes import credential_write, lock_account
from pyracast.notifications.models import NotificationSettings
from tests.support.account_sessions import (
    account,
    alongside,
    browser,
    capture_security_events,
    elsewhere,
    session_user,
    totp_clock,
    with_totp,
)
from tests.support.auth_lifecycle import AUTH, PASSWORD, submit, totp_code
from tests.support.passkeys import CONFIRM, LOGIN, MANAGE, SECOND, PasskeyDevice
from tests.support.step_up import forget_authority, proofs, with_proof

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
LIST = "/admin/passkeys/"
NEW = LIST + "new/"
VERIFY = NEW + "verify/"
RECOVERY = "account/authenticators/recovery-codes"
CONFIRMATION = "admin/workspace/confirm.html"
UP = AuthenticatorData.FLAG.UP
KEPT_KEY = b"Confirm with a passkey you"
FAULTS: dict[str, dict[str, Any]] = {
    "no-user-verification": {"flags": UP},
    "origin": {"origin": "https://evil.example"},
    "cross-origin": {"cross_origin": True},
    "rp": {"rp_id": "elsewhere.example"},
}


@pytest.fixture
def events(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> Callable[[], list[dict[str, Any]]]:
    return capture_security_events(caplog, monkeypatch)


def operator(name: str = "operator", *, superuser: bool = True) -> User:
    user = account(name)
    user.is_staff = True
    user.is_superuser = superuser
    user.save(update_fields=["is_staff", "is_superuser"])
    return user


def session(user: User, factor: Authenticator, *, confirmed: bool = False) -> Client:
    client = browser()
    client.force_login(user)
    with_proof(
        client, user, "mfa", age=0, reauthenticated=confirmed, type=factor.type, id=factor.pk
    )
    return client


def bridge(
    *, confirmed: bool = True, codes: bool = False
) -> tuple[Client, User, Authenticator, str]:
    user = operator()
    secret = with_totp(user)
    if codes:
        RecoveryCodes.activate(user)
    factor = Authenticator.objects.get(user=user, type=Authenticator.Type.TOTP)
    return session(user, factor, confirmed=confirmed), user, factor, secret


def passkey_operator() -> tuple[Client, User, Authenticator, PasskeyDevice]:
    user = operator()
    device = PasskeyDevice()
    factor = device.seed(user, "Computer")
    return session(user, factor), user, factor, device


def factors(user: User) -> list[str]:
    return list(
        Authenticator.objects.filter(user=user).order_by("type").values_list("type", flat=True)
    )


def console_post(
    client: Client, path: str, data: dict[str, Any] | str, *, json_answer: bool = False
) -> Any:
    token = client.get("/api/session/").json()["csrf_token"]
    if json_answer:
        return client.post(
            path,
            data,
            content_type="application/json",
            HTTP_X_CSRFTOKEN=token,
            HTTP_ACCEPT="application/json",
        )
    return client.post(path, data, HTTP_X_CSRFTOKEN=token)


def settings_change(client: Client, value: int = 8, expected: int = 5) -> Any:
    return console_post(
        client, "/admin/settings/", {"max_recipients": value, "expected_max_recipients": expected}
    )


def confirmed_page(response: Any) -> bool:
    return response.status_code == 403 and CONFIRMATION in [
        template.name for template in response.templates
    ]


def requested(client: Client, path: str) -> dict[str, Any]:
    response = client.get(AUTH + path)
    assert response.status_code == 200
    return dict(response.json()["data"]["request_options"]["publicKey"])


def failures(events: Callable[[], list[dict[str, Any]]], event: str) -> list[dict[str, Any]]:
    return [
        item
        for item in events()
        if item["event"] == event and item.get("authenticator_type") == "webauthn"
    ]


@pytest.mark.parametrize("fault", FAULTS)
def test_a_refused_passkey_confirmation_records_one_failure(
    fault: str, events: Callable[[], list[dict[str, Any]]]
) -> None:
    client, user, _, device = passkey_operator()
    options = requested(client, CONFIRM)
    refused = submit(client, CONFIRM, {"credential": device.assertion(options, **FAULTS[fault])})
    assert refused.status_code == 400
    assert proofs(client) == []
    assert confirmed_page(settings_change(client))
    lines = failures(events, "reauthentication_failed")
    assert len(lines) == 1
    assert lines[0]["user_id"] == user.pk


@pytest.mark.parametrize("fault", FAULTS)
def test_a_refused_passkey_sign_in_records_one_failure(
    fault: str, events: Callable[[], list[dict[str, Any]]]
) -> None:
    _, _, _, device = passkey_operator()
    client = browser()
    options = requested(client, LOGIN)
    refused = submit(client, LOGIN, {"credential": device.assertion(options, **FAULTS[fault])})
    assert refused.status_code == 400
    assert session_user(client) is None
    assert proofs(client) == []
    assert settings_change(client).status_code == 302
    assert len(failures(events, "mfa_failed")) == 1


def test_sign_in_refuses_a_passkey_removed_while_waiting_for_the_account_lock(
    monkeypatch: pytest.MonkeyPatch, events: Callable[[], list[dict[str, Any]]]
) -> None:
    _, user, factor, device = passkey_operator()
    client = browser()
    options = requested(client, LOGIN)

    def lock_after_removal(user_id: int) -> None:
        elsewhere(lambda: Authenticator.objects.filter(pk=factor.pk).delete())
        lock_account(user_id)

    monkeypatch.setattr(passkey_views, "lock_account", lock_after_removal)
    refused = submit(client, LOGIN, {"credential": device.assertion(options)})
    assert refused.status_code == 400
    assert [error["code"] for error in refused.json()["errors"]] == ["incorrect_code"]
    assert session_user(client) is None
    assert factors(user) == []
    assert len(failures(events, "mfa_failed")) == 1


@pytest.mark.parametrize("refusal", ["replay", "replaced", "expired", "removed"])
def test_a_passkey_challenge_cannot_be_reused_or_answered_after_removal(
    refusal: str, monkeypatch: pytest.MonkeyPatch, events: Callable[[], list[dict[str, Any]]]
) -> None:
    client, user, factor, device = passkey_operator()
    now = time.time()
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(passkey_ceremony, "time", clock)
    options = requested(client, CONFIRM)
    answer = {"credential": device.assertion(options)}
    expected = 409
    if refusal == "replay":
        assert submit(client, CONFIRM, answer).status_code == 200
    elif refusal == "replaced":
        requested(client, CONFIRM)
    elif refusal == "expired":
        clock.time = lambda: now + 300
    else:
        factor.delete()
        expected = 400
    before = proofs(client)
    assert submit(client, CONFIRM, answer).status_code == expected
    assert proofs(client) == before
    lines = failures(events, "reauthentication_failed")
    assert len(lines) == 1
    assert lines[0]["user_id"] == user.pk


def options_in(response: Any) -> dict[str, Any]:
    assert response.status_code == 200
    match = re.search(r'data-passkey-options="([^"]+)"', response.content.decode())
    assert match is not None
    return dict(json.loads(unescape(match[1]))["publicKey"])


def staged_options(client: Client, device: PasskeyDevice, name: str = "") -> dict[str, Any]:
    options = options_in(client.get(NEW))
    assert options["authenticatorSelection"]["residentKey"] == "required"
    assert options["authenticatorSelection"]["userVerification"] == "required"
    response = console_post(
        client, NEW, {"name": name, "credential": device.registration(options)}, json_answer=True
    )
    assert response.status_code == 200
    request_options = dict(response.json()["options"]["publicKey"])
    assert request_options["userVerification"] == "required"
    assert len(request_options["allowCredentials"]) == 1
    return request_options


def finish(client: Client, credential: dict[str, Any]) -> Any:
    return console_post(client, VERIFY, {"credential": credential}, json_answer=True)


def test_the_first_verified_passkey_replaces_the_code_and_keeps_the_console(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, user, factor, secret = bridge(codes=True)
    other = session(user, factor)
    now = time.time()
    totp_clock(monkeypatch, now)
    device = PasskeyDevice()
    options = staged_options(client, device, "Phone")
    assert factors(user) == ["recovery_codes", "totp"]
    assert session_user(other) == user.pk

    saved = finish(client, device.assertion(options))
    assert saved.status_code == 303
    assert saved["Location"] == LIST
    key = Authenticator.objects.get(user=user)
    assert key.type == "webauthn"
    assert session_user(other) is None
    assert other.get("/admin/").status_code == 302
    [proof] = proofs(client)
    assert (proof["method"], proof["type"], proof["id"]) == ("mfa", "webauthn", key.pk)
    assert now <= proof["at"] <= time.time()
    assert client.get("/admin/").status_code == 200
    NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 5})
    assert settings_change(client).status_code == 302
    assert NotificationSettings.objects.get().max_recipients == 8

    signing_in = browser()
    pending = submit(signing_in, "auth/login", {"email": user.email, "password": PASSWORD})
    assert pending.status_code == 401
    [flow] = [flow for flow in pending.json()["data"]["flows"] if flow.get("is_pending")]
    assert flow["types"] == ["webauthn"]
    denied = submit(signing_in, "auth/2fa/authenticate", {"code": totp_code(secret, now)})
    assert denied.status_code == 400


def request_for(client: Client, user: User) -> HttpRequest:
    request = RequestFactory().get("/admin/")
    request.user = user
    request.session = client.session
    return request


def test_a_fresh_authenticator_code_is_never_passkey_evidence() -> None:
    client, user, _, _ = bridge()
    assert not security.has_passkey_evidence(
        request_for(client, user), within=security.CONFIRMATION
    )


def test_passkey_confirmation_and_console_access_expire_at_their_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _, device = passkey_operator()
    now = time.time()
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(security, "time", clock)
    monkeypatch.setattr("allauth.account.internal.flows.login.time", clock)
    NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 5})
    assert device.verify(client, CONFIRM).status_code == 200
    clock.time = lambda: now + 299
    assert settings_change(client).status_code == 302
    clock.time = lambda: now + 300
    refused = settings_change(client, 9, 8)
    assert confirmed_page(refused)
    assert b"Use passkey" in refused.content
    assert b'name="code"' not in refused.content
    assert NotificationSettings.objects.get().max_recipients == 8

    clock.time = lambda: now + 3599
    assert client.get("/admin/").status_code == 200
    clock.time = lambda: now + 3600
    assert confirmed_page(client.get("/admin/"))


def test_console_confirmation_returns_to_the_requested_page_after_passkey_use() -> None:
    client, _, _, device = passkey_operator()
    path = reverse("admin:workspace_confirm")
    destination = reverse("admin:workspace_passkeys")
    page = client.get(path, {"next": destination})
    assert page.status_code == 200
    assert b'data-passkey-action="confirm"' in page.content
    assert f'name="next" value="{destination}"'.encode() in page.content

    answer = {"next": destination, "passkey": "1"}
    assert console_post(client, path, answer).status_code == 400
    assert proofs(client) == []
    assert device.verify(client, CONFIRM).status_code == 200
    assert console_post(client, path, {"next": destination}).status_code == 400
    confirmed = console_post(client, path, answer)
    assert (confirmed.status_code, confirmed["Location"]) == (302, destination)
    assert b"Confirmed with your passkey." in client.get(destination).content


def test_passkey_evidence_obeys_the_requested_window_and_live_factor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, user, factor, _ = passkey_operator()
    window = security.ProofWindow(lambda: 60, sign_in_counts=False)
    assert not security.has_passkey_evidence(request_for(client, user), within=window)
    with_proof(client, user, "mfa", age=0, reauthenticated=True, type=factor.type, id=factor.pk)
    request = request_for(client, user)
    [record] = proofs(client)
    clock = SimpleNamespace(time=lambda: record["at"] + 59)
    monkeypatch.setattr(security, "time", clock)
    assert security.has_passkey_evidence(request, within=window)
    clock.time = lambda: record["at"] + 60
    assert not security.has_passkey_evidence(request, within=window)
    clock.time = lambda: record["at"] + 59
    factor.delete()
    assert not security.has_passkey_evidence(request, within=window)


def test_the_authenticator_code_bridge_still_opens_and_confirms_console_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _, secret = bridge(confirmed=False)
    assert client.get("/admin/").status_code == 200
    now = time.time()
    totp_clock(monkeypatch, now)
    confirmation = console_post(client, "/admin/confirm/", {"code": totp_code(secret, now)})
    assert confirmation.status_code == 302
    NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 5})
    assert settings_change(client).status_code == 302
    assert NotificationSettings.objects.get().max_recipients == 8


def test_the_bridge_console_offers_a_passkey() -> None:
    client, _, _, _ = bridge()
    overview = client.get("/admin/")
    assert overview.status_code == 200
    assert b"Protect the console with a passkey." in overview.content
    assert b'href="/admin/passkeys/new/"' in overview.content
    response = client.get(LIST)
    assert response.status_code == 200
    assert b"No passkeys yet." in response.content


def test_an_operator_with_no_factor_cannot_sign_in(
    events: Callable[[], list[dict[str, Any]]],
) -> None:
    user = operator()
    denied = submit(browser(), "auth/login", {"email": user.email, "password": PASSWORD})
    assert denied.status_code == 400
    assert any(
        item["event"] == "login_refused" and item["reason"] == "mfa_not_provisioned"
        for item in events()
    )


def removal(key: Authenticator) -> str:
    return f"{LIST}{key.pk}/removal/"


@pytest.mark.parametrize("role", ["member", "workspace-admin", "staff", "anonymous"])
def test_only_the_platform_administrator_reaches_operator_passkey_routes(role: str) -> None:
    key = PasskeyDevice().seed(operator(), "Computer")
    client = browser()
    if role != "anonymous":
        user = operator("staff", superuser=False) if role == "staff" else account(role)
        if role != "staff":
            tenant = Tenant.objects.create(name="Customer workspace")
            membership_role = (
                WorkspaceRole.ADMIN if role == "workspace-admin" else WorkspaceRole.VIEWER
            )
            Membership.objects.create(user=user, tenant=tenant, role=membership_role)
        with_totp(user)
        client = session(user, Authenticator.objects.get(user=user), confirmed=True)
    initial = proofs(client)
    assert role == "anonymous" or initial
    authenticators = Authenticator.objects.order_by("pk").values_list(
        "pk", "user_id", "type", "data"
    )
    factors_before = list(authenticators)
    for address in (LIST, NEW, VERIFY, removal(key)):
        for response in (client.get(address), console_post(client, address, {})):
            assert response.status_code == 302
            login = urlsplit(response["Location"])
            assert login.path == "/admin/login/"
            assert parse_qs(login.query) == {"next": [address]}
            redirect = client.get(response["Location"])
            assert redirect.status_code == 302
            target = urlsplit(redirect["Location"])
            assert target.path == "/app/"
            assert parse_qs(target.query) == ({"next": [address]} if role == "anonymous" else {})
    assert list(authenticators.all()) == factors_before
    assert proofs(client) == initial


def test_the_operator_enrolment_is_in_the_console() -> None:
    client, user, _, _ = bridge()
    assert client.get(AUTH + MANAGE).status_code == 403
    assert submit(client, MANAGE, {}).status_code == 403
    assert factors(user) == ["totp"]
    assert client.get(LIST).status_code == 200
    assert client.get(NEW).status_code == 200


@pytest.mark.parametrize("method", ["get", "head", "post", "put", "patch", "delete", "options"])
def test_platform_recovery_codes_are_never_read_or_replaced(method: str) -> None:
    client, user, _, _ = bridge(codes=True)
    row = Authenticator.objects.get(user=user, type="recovery_codes")
    data = row.data
    token = client.get("/api/session/").json()["csrf_token"]
    response = client.generic(method.upper(), AUTH + RECOVERY, HTTP_X_CSRFTOKEN=token)
    assert response.status_code == 403
    row.refresh_from_db()
    assert row.data == data


def test_opening_enrolment_requires_a_recent_confirmation() -> None:
    client, _, _, _ = bridge(confirmed=False)
    response = client.get(NEW)
    assert confirmed_page(response)
    assert f'value="{NEW}"'.encode() in response.content


@pytest.mark.parametrize(
    "refusal",
    ["no-user-verification", "expired", "foreign", "no-credential-data", "malformed-json"],
)
def test_refused_passkey_registration_keeps_the_bridge(
    refusal: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, user, _, _ = bridge()
    now = time.time()
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(passkey_ceremony, "time", clock)
    options = options_in(client.get(NEW))
    flags = UP if refusal == "no-user-verification" else UP | AuthenticatorData.FLAG.UV
    if refusal == "expired":
        clock.time = lambda: now + 300
    if refusal == "foreign":
        options_in(client.get(NEW))
    credential = PasskeyDevice().registration(
        options, flags=flags, include_credential_data=refusal != "no-credential-data"
    )
    result = console_post(
        client,
        NEW,
        "{" if refusal == "malformed-json" else {"credential": credential},
        json_answer=True,
    )
    assert result.status_code == (409 if refusal == "expired" else 400)
    assert factors(user) == ["totp"]
    assert finish(client, {}).status_code == 409


def test_a_registration_sent_as_the_verifying_use_is_refused_once(
    events: Callable[[], list[dict[str, Any]]],
) -> None:
    client, user, _, _ = bridge(codes=True)
    device = PasskeyDevice()
    staged = staged_options(client, device)
    registration = PasskeyDevice().registration(
        {
            "user": {"id": websafe_encode(user_pk_to_url_str(user).encode())},
            "rp": {"id": staged["rpId"]},
            "challenge": staged["challenge"],
        }
    )
    assert finish(client, registration).status_code == 400
    assert factors(user) == ["recovery_codes", "totp"]
    assert len(failures(events, "mfa_failed")) == 1
    assert finish(client, device.assertion(staged)).status_code == 409


def malformed(client: Client, path: str) -> Any:
    token = client.get("/api/session/").json()["csrf_token"]
    return client.post(AUTH + path, "{", content_type="application/json", HTTP_X_CSRFTOKEN=token)


@pytest.mark.parametrize("password_first", [False, True])
def test_a_malformed_passkey_answer_is_refused_once(
    password_first: bool, events: Callable[[], list[dict[str, Any]]]
) -> None:
    signed_in, user, _, device = passkey_operator()
    client, path, event = signed_in, CONFIRM, "reauthentication_failed"
    if password_first:
        client, path, event = browser(), SECOND, "mfa_failed"
        pending = submit(client, "auth/login", {"email": user.email, "password": PASSWORD})
        assert pending.status_code == 401
    options = requested(client, path)
    assert malformed(client, path).status_code == 400
    lines = failures(events, event)
    assert [line["user_id"] for line in lines] == [user.pk]
    assert submit(client, path, {"credential": device.assertion(options)}).status_code == 409


def test_an_incomplete_passkey_confirmation_returns_a_field_error_and_spends_the_challenge(
    events: Callable[[], list[dict[str, Any]]],
) -> None:
    client, user, _, device = passkey_operator()
    options = requested(client, CONFIRM)
    response = submit(client, CONFIRM, {"credential": {"id": "incomplete"}})
    assert response.status_code == 400
    assert [error["code"] for error in response.json()["errors"]] == ["incorrect_code"]
    assert proofs(client) == []
    assert [line["user_id"] for line in failures(events, "reauthentication_failed")] == [user.pk]
    assert submit(client, CONFIRM, {"credential": device.assertion(options)}).status_code == 409


@pytest.mark.parametrize(
    "refusal",
    ["another-key", "no-user-verification", "expired", "replaced", "confirmation-expired"],
)
def test_refused_verifying_use_keeps_the_bridge(
    refusal: str, monkeypatch: pytest.MonkeyPatch, events: Callable[[], list[dict[str, Any]]]
) -> None:
    client, user, _, _ = bridge(codes=True)
    device = PasskeyDevice()
    now = time.time()
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(passkey_ceremony, "time", clock)
    options = staged_options(client, device)
    flags = UP if refusal == "no-user-verification" else UP | AuthenticatorData.FLAG.UV
    answer = (PasskeyDevice() if refusal == "another-key" else device).assertion(
        options, flags=flags
    )
    if refusal == "expired":
        clock.time = lambda: now + 300
    elif refusal == "replaced":
        staged_options(client, PasskeyDevice())
    if refusal == "confirmation-expired":
        with monkeypatch.context() as expired_confirmation:
            expired_confirmation.setattr(security, "time", SimpleNamespace(time=lambda: now + 300))
            assert confirmed_page(finish(client, answer))
    else:
        result = finish(client, answer)
        assert result.status_code == (409 if refusal in {"expired", "replaced"} else 400)
    assert factors(user) == ["recovery_codes", "totp"]
    assert not OutboundMail.objects.filter(recipient=user.email).exists()
    assert len(failures(events, "mfa_failed")) == 1
    if refusal == "confirmation-expired":
        assert finish(client, answer).status_code == 409


def test_activation_refuses_when_confirmation_expires_during_the_account_lock_wait(
    monkeypatch: pytest.MonkeyPatch, events: Callable[[], list[dict[str, Any]]]
) -> None:
    client, user, _, _ = bridge(codes=True)
    device = PasskeyDevice()
    answer = device.assertion(staged_options(client, device))
    [proof] = proofs(client)
    clock = SimpleNamespace(time=lambda: proof["at"] + 299)
    monkeypatch.setattr(security, "time", clock)

    @contextmanager
    def after_wait(request: HttpRequest) -> Iterator[str]:
        with credential_write(request) as authority:
            clock.time = lambda: proof["at"] + 300
            yield authority

    monkeypatch.setattr(operator_passkeys, "credential_write", after_wait)
    assert confirmed_page(finish(client, answer))
    assert factors(user) == ["recovery_codes", "totp"]
    assert not OutboundMail.objects.filter(recipient=user.email).exists()
    assert [line["user_id"] for line in failures(events, "mfa_failed")] == [user.pk]


def test_activation_keeps_the_existing_passkey_when_the_device_returns_it_again(
    events: Callable[[], list[dict[str, Any]]],
) -> None:
    client, user, first, device = passkey_operator()
    assert device.verify(client, CONFIRM).status_code == 200
    options = staged_options(client, device, "Duplicate")
    assert finish(client, device.assertion(options)).status_code == 400
    assert Authenticator.objects.get(user=user).pk == first.pk
    assert b"Computer" in client.get(LIST).content
    assert not OutboundMail.objects.filter(recipient=user.email).exists()
    assert [line["user_id"] for line in failures(events, "mfa_failed")] == [user.pk]


@pytest.mark.parametrize("codes", [False, True])
def test_activation_queues_one_notice_and_audits_only_committed_factor_changes(
    codes: bool, events: Callable[[], list[dict[str, Any]]]
) -> None:
    client, user, _, _ = bridge(codes=codes)
    device = PasskeyDevice()
    options = staged_options(client, device)
    assert not OutboundMail.objects.filter(recipient=user.email).exists()
    assert finish(client, device.assertion(options)).status_code == 303
    assert factors(user) == ["webauthn"]
    assert list(
        OutboundMail.objects.filter(recipient=user.email).values_list("kind", flat=True)
    ) == [OutboundMailKind.WEBAUTHN_ADDED]
    changes = [
        (line["event"], line["authenticator_type"])
        for line in events()
        if line["event"] in {"mfa_added", "mfa_removed"}
    ]
    assert sorted(changes) == sorted(
        [("mfa_added", "webauthn"), ("mfa_removed", "totp")]
        + ([("mfa_removed", "recovery_codes")] if codes else [])
    )


def test_an_activation_that_cannot_queue_its_notice_keeps_the_bridge(
    monkeypatch: pytest.MonkeyPatch, events: Callable[[], list[dict[str, Any]]]
) -> None:
    client, user, factor, _ = bridge(codes=True)
    other = session(user, factor)
    device = PasskeyDevice()
    options = staged_options(client, device)
    original = AccountAdapter.send_notification_mail

    def fail_after_queuing(self: AccountAdapter, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        raise RuntimeError("notice write failed")

    monkeypatch.setattr(AccountAdapter, "send_notification_mail", fail_after_queuing)
    with pytest.raises(RuntimeError, match="notice write failed"):
        finish(client, device.assertion(options))
    assert factors(user) == ["recovery_codes", "totp"]
    assert session_user(other) == user.pk
    assert not OutboundMail.objects.filter(recipient=user.email).exists()
    assert all(line["event"] not in {"mfa_added", "mfa_removed"} for line in events())


def test_another_passkey_keeps_the_existing_one_and_gets_a_default_name(
    events: Callable[[], list[dict[str, Any]]],
) -> None:
    client, user, _, first = passkey_operator()
    assert first.verify(client, CONFIRM).status_code == 200
    second = PasskeyDevice()
    options = staged_options(client, second)
    assert finish(client, second.assertion(options)).status_code == 303
    assert factors(user) == ["webauthn", "webauthn"]
    assert Authenticator.objects.filter(user=user, data__name="Passkey 2").exists()
    assert all(line["event"] != "mfa_removed" for line in events())


def test_the_only_passkey_cannot_be_removed() -> None:
    client, _, key, device = passkey_operator()
    response = client.get(LIST)
    assert response.status_code == 200
    assert removal(key).encode() not in response.content
    assert re.search(rb"Added \d{1,2} \w{3} \d{4}, \d\d:\d\d UTC", response.content)
    assert device.verify(client, CONFIRM).status_code == 200
    response = console_post(client, removal(key), {})
    assert response.status_code == 400
    assert b"Add another passkey first." in response.content
    assert Authenticator.objects.filter(pk=key.pk).exists()


def kept_key_asked(response: Any) -> bool:
    return (
        response.status_code == 403
        and KEPT_KEY in response.content
        and b'data-passkey-action="removal"' in response.content
    )


def fresh_for(response: Any) -> int:
    match = re.search(rb'data-passkey-fresh-for="(\d+)"', response.content)
    assert match is not None
    return int(match[1])


def test_removal_requires_confirmation_with_a_passkey_that_stays(
    events: Callable[[], list[dict[str, Any]]],
) -> None:
    client, user, first, first_device = passkey_operator()
    kept_device = PasskeyDevice()
    kept_device.seed(user, "Phone")
    other = session(user, first)
    assert session_user(other) == user.pk
    unproven = browser()
    unproven.force_login(user)
    with_proof(unproven, user, "mfa", age=3600, reauthenticated=True, type=first.type, id=first.pk)
    assert confirmed_page(unproven.get(removal(first)))
    assert confirmed_page(console_post(unproven, removal(first), {}))
    opened = client.get(removal(first))
    assert opened.status_code == 200
    assert KEPT_KEY in opened.content
    stale = console_post(client, removal(first), {})
    assert kept_key_asked(stale)
    assert fresh_for(stale) == 0
    assert first_device.verify(client, CONFIRM).status_code == 200
    target_confirmed = client.get(removal(first))
    assert fresh_for(target_confirmed) == 0
    assert KEPT_KEY in target_confirmed.content
    denied = console_post(client, removal(first), {})
    assert kept_key_asked(denied)
    assert Authenticator.objects.filter(pk=first.pk).exists()
    assert kept_device.verify(client, CONFIRM).status_code == 200
    kept_confirmed = client.get(removal(first))
    assert fresh_for(kept_confirmed) > 0
    assert KEPT_KEY not in kept_confirmed.content
    assert console_post(client, removal(first), {}).status_code == 302
    assert not Authenticator.objects.filter(pk=first.pk).exists()
    assert session_user(other) is None
    assert list(
        OutboundMail.objects.filter(recipient=user.email).values_list("kind", flat=True)
    ) == [OutboundMailKind.WEBAUTHN_REMOVED]
    assert len(failures(events, "mfa_removed")) == 1


def test_a_passkey_from_another_account_cannot_be_removed() -> None:
    client, _, _, device = passkey_operator()
    foreign = PasskeyDevice().seed(operator("another"), "Another device")
    assert device.verify(client, CONFIRM).status_code == 200
    assert console_post(client, removal(foreign), {}).status_code == 404
    assert Authenticator.objects.filter(pk=foreign.pk).exists()


def test_removal_from_a_session_without_current_authority_requires_a_kept_key() -> None:
    client, user, first, _ = passkey_operator()
    phone = PasskeyDevice()
    kept = phone.seed(user, "Phone")
    assert phone.verify(client, CONFIRM).status_code == 200
    forget_authority(client)

    refused = console_post(client, removal(first), {})
    assert kept_key_asked(refused)
    assert fresh_for(refused) == 0
    assert set(Authenticator.objects.filter(user=user).values_list("pk", flat=True)) == {
        first.pk,
        kept.pk,
    }
    assert not OutboundMail.objects.filter(recipient=user.email).exists()


def test_parallel_removal_leaves_one_working_passkey() -> None:
    first_client, user, first, first_device = passkey_operator()
    second_device = PasskeyDevice()
    second = second_device.seed(user, "Phone")
    second_client = session(user, second)
    assert second_device.verify(first_client, CONFIRM).status_code == 200
    assert first_device.verify(second_client, CONFIRM).status_code == 200
    responses: list[Any] = []
    with transaction.atomic():
        User.objects.select_for_update(no_key=True).get(pk=user.pk)
        pending = alongside(
            lambda: responses.append(console_post(second_client, removal(second), {}))
        )
        response = console_post(first_client, removal(first), {})
    pending.result(timeout=10)
    assert response.status_code == 302
    assert response["Location"] == LIST
    assert responses[0].get("Location") != LIST
    assert factors(user) == ["webauthn"]


@pytest.mark.parametrize("password_first", [False, True])
def test_an_operator_can_sign_in_with_a_passkey(password_first: bool) -> None:
    _, user, _, device = passkey_operator()
    client = browser()
    if password_first:
        pending = submit(client, "auth/login", {"email": user.email, "password": PASSWORD})
        assert pending.status_code == 401
    result = device.verify(client, SECOND if password_first else LOGIN)
    assert result.status_code == 200
    assert client.get("/api/session/").json()["user"]["can_admin"]
    overview = client.get("/admin/")
    assert overview.status_code == 200
    assert CONFIRMATION not in [template.name for template in overview.templates]
    assert proofs(client) == []


def test_support_entry_requires_a_recent_passkey_confirmation() -> None:
    client, user, _, device = passkey_operator()
    tenant = Tenant.objects.create(name="Customer workspace")
    workspace = reverse("admin:workspace_tenant", args=[tenant.pk])
    entry = reverse("admin:workspace_support_open", args=[tenant.pk])
    response = client.get(workspace)
    assert response.status_code == 200
    assert b'name="code"' not in response.content
    assert b'data-passkey-action="support"' in response.content
    denied = console_post(client, entry, {"reason": "Ticket 12"})
    assert denied.status_code == 400
    assert b'value="Ticket 12"' in denied.content
    assert not SupportVisit.objects.exists()
    assert device.verify(client, CONFIRM).status_code == 200
    missing_reason = console_post(client, entry, {"reason": ""})
    assert missing_reason.status_code == 400
    assert b"This field is required." in missing_reason.content
    assert not SupportVisit.objects.exists()
    opened = console_post(client, entry, {"reason": "Ticket 12"})
    assert (opened.status_code, opened["Location"]) == (303, f"/app/w/{tenant.pk}/")
    assert SupportVisit.objects.get(user=user, tenant_id=tenant.pk).reason == "Ticket 12"


def test_support_page_asks_for_a_passkey_if_the_confirming_key_is_removed_during_the_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, user, _, _ = passkey_operator()
    phone = PasskeyDevice()
    confirmed = phone.seed(user, "Phone")
    assert phone.verify(client, CONFIRM).status_code == 200
    tenant = Tenant.objects.create(name="Customer workspace")
    current_visit = support.current_visit

    def visit_after_removal(request: HttpRequest) -> SupportVisit | None:
        elsewhere(lambda: Authenticator.objects.filter(pk=confirmed.pk).delete())
        return current_visit(request)

    monkeypatch.setattr(support, "current_visit", visit_after_removal)
    response = client.get(reverse("admin:workspace_tenant", args=[tenant.pk]))
    assert response.status_code == 200
    assert b'data-passkey-action="support"' in response.content
    assert fresh_for(response) == 0
    assert factors(user) == ["webauthn"]
