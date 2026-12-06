import json
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.test import Client, override_settings
from django.urls import URLPattern, URLResolver, get_resolver, path
from django.utils import timezone
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.api.permissions import ROUTE_POLICIES, Access, Policy, RoutePolicy
from pyracast.api.session import SessionView
from pyracast.plants.capacity import Values
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from tests.support.api import verified_admin
from tests.support.domain import make_system, plant_today
from tests.support.support_visits import (
    open_path,
    operator_in_visit,
    operator_session,
    support_headers,
    visits,
)

OPENAPI = Path(__file__).resolve().parents[1] / "web" / "openapi.json"
TENANT = "api/tenants/<int:tenant_id>/"
REGION = TENANT + "regions/<int:region_id>/"
PLANT = REGION + "plants/<int:plant_id>/"
PUBLIC, ACCOUNT, MEMBER, ADMIN = "public", "account", "member", "admin"
FORECAST, DAYS, IMPORT, SUBMISSION, INVITATION = (
    "forecast",
    "days",
    "production_import",
    "submission",
    "invitation",
)
POLICIES: dict[str, dict[str, tuple[str, str | None]]] = {
    "api/csp-reports/": {"POST": (PUBLIC, None)},
    "api/session/": {"GET": (PUBLIC, None)},
    "api/session/language/": {"POST": (PUBLIC, None)},
    "api/session/support/end/": {"POST": (ACCOUNT, None)},
    "api/tenants/": {"GET": (ACCOUNT, None)},
    "api/invitations/accept/": {"POST": (ACCOUNT, SUBMISSION)},
    "api/invitations/preview/": {"POST": (PUBLIC, INVITATION)},
    TENANT + "change-requests/": {"GET": (MEMBER, None)},
    TENANT + "change-requests/<int:request_id>/": {"GET": (MEMBER, None)},
    TENANT + "change-requests/<int:request_id>/approve/": {"POST": (ADMIN, None)},
    TENANT + "change-requests/<int:request_id>/reject/": {"POST": (ADMIN, None)},
    TENANT + "change-requests/<int:request_id>/seen/": {"POST": (MEMBER, None)},
    TENANT + "change-requests/seen/": {"POST": (MEMBER, None)},
    TENANT + "change-requests/<int:request_id>/withdraw/": {"POST": (MEMBER, None)},
    TENANT + "invitations/": {"GET": (ADMIN, None), "POST": (ADMIN, None)},
    TENANT + "invitations/<int:invitation_id>/": {"DELETE": (ADMIN, None)},
    TENANT + "invitations/<int:invitation_id>/resend/": {"POST": (ADMIN, None)},
    TENANT + "members/": {"GET": (ADMIN, None)},
    TENANT + "members/<int:user_id>/": {"DELETE": (ADMIN, None)},
    TENANT + "sites/": {"GET": (MEMBER, None), "POST": (ADMIN, SUBMISSION)},
    TENANT + "sites/location-check/": {"POST": (ADMIN, SUBMISSION)},
    TENANT + "trash/regions/": {"GET": (ADMIN, None)},
    REGION: {"DELETE": (ADMIN, None)},
    REGION + "location-change-requests/": {
        "GET": (MEMBER, None),
        "POST": (ADMIN, SUBMISSION),
    },
    REGION + "location-change-requests/<int:request_id>/withdraw/": {"POST": (ADMIN, None)},
    REGION + "plants/": {"GET": (MEMBER, None), "POST": (ADMIN, None)},
    REGION + "reminders/": {"GET": (MEMBER, None), "PUT": (ADMIN, None)},
    REGION + "reminders/preview/": {"POST": (ADMIN, None)},
    REGION + "restore/": {"POST": (ADMIN, SUBMISSION)},
    REGION + "resubmit/": {"POST": (ADMIN, SUBMISSION)},
    PLANT: {"PUT": (ADMIN, None)},
    PLANT + "capacity/": {"POST": (ADMIN, None)},
    PLANT + "change-requests/incidents/": {"POST": (MEMBER, SUBMISSION)},
    PLANT + "change-requests/production/": {"POST": (MEMBER, IMPORT)},
    PLANT + "days/": {"GET": (MEMBER, DAYS)},
    PLANT + "forecast/": {"GET": (MEMBER, FORECAST)},
    PLANT + "outage-candidates/": {"GET": (MEMBER, None)},
    PLANT + "outage-candidates/<int:candidate_id>/confirm/": {"POST": (ADMIN, None)},
    PLANT + "outage-candidates/<int:candidate_id>/link/": {"POST": (ADMIN, None)},
    PLANT + "outage-candidates/<int:candidate_id>/reject/": {"POST": (ADMIN, None)},
    PLANT + "outages/": {"GET": (MEMBER, None), "POST": (ADMIN, None)},
    PLANT + "outages/<int:incident_id>/": {"PUT": (ADMIN, None)},
    PLANT + "outages/<int:incident_id>/cancel/": {"POST": (ADMIN, None)},
    PLANT + "outages/<int:incident_id>/resolve/": {"POST": (ADMIN, None)},
    PLANT + "performance/": {"GET": (MEMBER, FORECAST)},
    PLANT + "performance/export/": {"GET": (MEMBER, FORECAST)},
    PLANT + "production-plan/": {"POST": (ADMIN, IMPORT)},
    PLANT + "production-source/": {"GET": (MEMBER, None)},
    PLANT + "production/": {"GET": (MEMBER, None)},
    PLANT + "production/changes/": {"POST": (ADMIN, IMPORT)},
    PLANT + "production/preview/": {"POST": (ADMIN, IMPORT)},
}
ROLES = ("anonymous", "outsider", "platform_admin", "viewer", "workspace_admin")
SIGNED_OUT = {"anonymous": (401, "not_authenticated")}
NOT_A_MEMBER = {
    **SIGNED_OUT,
    "outsider": (403, "membership_required"),
    "platform_admin": (403, "membership_required"),
}
REFUSALS: dict[str, dict[str, tuple[int, str]]] = {
    PUBLIC: {},
    ACCOUNT: SIGNED_OUT,
    MEMBER: NOT_A_MEMBER,
    ADMIN: {**NOT_A_MEMBER, "viewer": (403, "workspace_admin_required")},
}
OK, NO_CONTENT = (200, None), (204, None)
INVALID, NOT_FOUND = (400, "invalid_request"), (404, "not_found")
# Admitted roles' answers with a real tenant, region and plant, other ids absent and body {}.
ANSWERS: dict[str, dict[str, tuple[int, str | None]]] = {
    "api/csp-reports/": {"POST": (415, "unsupported_media_type")},
    "api/session/": {"GET": OK},
    "api/session/language/": {"POST": INVALID},
    "api/session/support/end/": {"POST": NO_CONTENT},
    "api/tenants/": {"GET": OK},
    "api/invitations/accept/": {"POST": INVALID},
    "api/invitations/preview/": {"POST": (400, "invitation_unavailable")},
    TENANT + "change-requests/": {"GET": OK},
    TENANT + "change-requests/<int:request_id>/": {"GET": NOT_FOUND},
    TENANT + "change-requests/<int:request_id>/approve/": {"POST": INVALID},
    TENANT + "change-requests/<int:request_id>/reject/": {"POST": INVALID},
    TENANT + "change-requests/<int:request_id>/seen/": {"POST": NOT_FOUND},
    TENANT + "change-requests/seen/": {"POST": OK},
    TENANT + "change-requests/<int:request_id>/withdraw/": {"POST": NOT_FOUND},
    TENANT + "invitations/": {"GET": OK, "POST": INVALID},
    TENANT + "invitations/<int:invitation_id>/": {"DELETE": (400, "invitation_unavailable")},
    TENANT + "invitations/<int:invitation_id>/resend/": {"POST": (400, "invitation_unavailable")},
    TENANT + "members/": {"GET": OK},
    TENANT + "members/<int:user_id>/": {"DELETE": NO_CONTENT},
    TENANT + "sites/": {"GET": OK, "POST": INVALID},
    TENANT + "sites/location-check/": {"POST": INVALID},
    TENANT + "trash/regions/": {"GET": OK},
    REGION: {"DELETE": NO_CONTENT},
    REGION + "location-change-requests/": {"GET": OK, "POST": INVALID},
    REGION + "location-change-requests/<int:request_id>/withdraw/": {"POST": NOT_FOUND},
    REGION + "plants/": {"GET": OK, "POST": INVALID},
    REGION + "reminders/": {"GET": OK, "PUT": INVALID},
    REGION + "reminders/preview/": {"POST": INVALID},
    REGION + "restore/": {"POST": OK},
    REGION + "resubmit/": {"POST": INVALID},
    PLANT: {"PUT": INVALID},
    PLANT + "capacity/": {"POST": INVALID},
    PLANT + "change-requests/incidents/": {"POST": INVALID},
    PLANT + "change-requests/production/": {"POST": INVALID},
    PLANT + "days/": {"GET": OK},
    PLANT + "forecast/": {"GET": OK},
    PLANT + "outage-candidates/": {"GET": OK},
    PLANT + "outage-candidates/<int:candidate_id>/confirm/": {"POST": INVALID},
    PLANT + "outage-candidates/<int:candidate_id>/link/": {"POST": INVALID},
    PLANT + "outage-candidates/<int:candidate_id>/reject/": {"POST": INVALID},
    PLANT + "outages/": {"GET": OK, "POST": INVALID},
    PLANT + "outages/<int:incident_id>/": {"PUT": INVALID},
    PLANT + "outages/<int:incident_id>/cancel/": {"POST": INVALID},
    PLANT + "outages/<int:incident_id>/resolve/": {"POST": INVALID},
    PLANT + "performance/": {"GET": OK},
    PLANT + "performance/export/": {"GET": OK},
    PLANT + "production-plan/": {"POST": INVALID},
    PLANT + "production-source/": {"GET": OK},
    PLANT + "production/": {"GET": OK},
    PLANT + "production/changes/": {"POST": INVALID},
    PLANT + "production/preview/": {"POST": INVALID},
}


class UnlistedView(APIView):
    def get(self, request: Request, **_kwargs: Any) -> Response:
        return Response({"served": True})


urlpatterns = [
    path("api/unlisted/", UnlistedView.as_view()),
    path("api/unlisted/session/", SessionView.as_view()),
]


def _walk(
    patterns: list[URLPattern | URLResolver], prefix: str = ""
) -> Iterator[tuple[str, Callable[..., Any]]]:
    for pattern in patterns:
        if isinstance(pattern, URLResolver):
            yield from _walk(pattern.url_patterns, prefix + str(pattern.pattern))
        else:
            yield prefix + str(pattern.pattern), pattern.callback


def framework_views() -> dict[str, type[APIView]]:
    return {
        route: view
        for route, callback in _walk(get_resolver().url_patterns)
        if isinstance(view := getattr(callback, "cls", None), type) and issubclass(view, APIView)
    }


def test_every_framework_route_and_method_has_exactly_one_policy() -> None:
    table = ROUTE_POLICIES
    expected = {
        route: {
            method.upper()
            for method in view.http_method_names
            if method not in {"head", "options"} and hasattr(view, method)
        }
        for route, view in framework_views().items()
    }
    assert {route: set(methods) for route, methods in table.items()} == expected


def test_every_framework_view_takes_its_permission_from_the_route_policy() -> None:
    views = framework_views()
    assert {
        route: [type(permission) for permission in view().get_permissions()]
        for route, view in views.items()
    } == {route: [RoutePolicy] for route in views}


def test_the_policy_table_is_the_reviewed_access_matrix() -> None:
    table = ROUTE_POLICIES
    assert {
        route: {method: (rule.access, rule.throttle) for method, rule in methods.items()}
        for route, methods in table.items()
    } == POLICIES


def client_for(role: str, tenant_id: int, admin: User) -> Client:
    if role == "platform_admin":
        return verified_admin()[0]
    client = Client(raise_request_exception=False)
    if role == "workspace_admin":
        client.force_login(admin)
    elif role in {"outsider", "viewer"}:
        user = User.objects.create_user(username=role)
        if role == "viewer":
            Membership.objects.create(user=user, tenant_id=tenant_id, role=WorkspaceRole.VIEWER)
        client.force_login(user)
    return client


def concrete(route: str, ids: dict[str, int]) -> str:
    for name, value in ids.items():
        route = route.replace(f"<int:{name}>", str(value))
    return "/" + route


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("route", "method"),
    [(route, method) for route, methods in POLICIES.items() for method in methods],
)
def test_each_role_meets_the_route_policy(route: str, method: str) -> None:
    system = make_system()
    plant = create_plant(
        system.member,
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), mounting_type="fixed", name="Plant"),
        Values(10, 10),
    )
    access = POLICIES[route][method][0]
    present = {"tenant_id": system.tenant.pk, "region_id": system.region.pk, "plant_id": plant.pk}
    absent = dict.fromkeys(
        ("request_id", "invitation_id", "user_id", "incident_id", "candidate_id"), 999999
    )
    url = concrete(route, {**present, **absent})
    if route.endswith("/forecast/"):
        url += f"?date={timezone.localdate(timezone=ZoneInfo(system.region.timezone))}"
    outcomes = {}
    for role in ROLES:
        client = client_for(role, system.tenant.pk, system.member)
        response = client.generic(method, url, b"{}", content_type="application/json")
        code = response.json()["code"] if response.status_code >= 400 else None
        outcomes[role] = (response.status_code, code)
    assert outcomes == {role: REFUSALS[access].get(role, ANSWERS[route][method]) for role in ROLES}


@pytest.mark.django_db
@pytest.mark.urls("tests.test_route_policy")
@pytest.mark.parametrize("unlisted", ["/api/unlisted/", "/api/unlisted/session/"])
def test_a_route_without_a_policy_is_refused(unlisted: str) -> None:
    assert Client().get(unlisted).status_code == 401
    client = Client()
    client.force_login(User.objects.create_user(username="person"))
    response = client.get(unlisted)
    assert response.status_code == 403
    assert response.json()["code"] == "permission_denied"


@pytest.mark.django_db
def test_a_method_without_a_policy_answers_405_before_the_view_runs() -> None:
    system = make_system()
    client = Client()
    client.force_login(system.member)
    members = f"/api/tenants/{system.tenant.pk}/members/"
    response = client.options(members)
    assert response.status_code == 405
    assert response.json()["code"] == "method_not_allowed"
    assert client.head(members).status_code == 200
    outsider = Client()
    outsider.force_login(User.objects.create_user(username="outsider"))
    assert outsider.head(members).status_code == 403


def test_operations_document_the_refusals_their_policy_allows() -> None:
    schema = json.loads(OPENAPI.read_text(encoding="utf-8"))
    documented = {}
    for route, methods in schema["paths"].items():
        for method, operation in methods.items():
            documented[(route, method)] = sorted(
                status for status in operation["responses"] if status.startswith(("4", "5"))
            )
    error = {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}
    conflicts = [
        {"application/json": {"schema": {"$ref": f"#/components/schemas/{name}"}}}
        for name in ("IncidentConflict", "PlantConflict")
    ]
    candidate_conflict = {
        "application/json": {"schema": {"$ref": "#/components/schemas/OutageCandidateConflict"}}
    }
    plant = "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/"
    candidate_reviews = {
        (f"{plant}outage-candidates/{{candidate_id}}/{action}/", "post")
        for action in ("confirm", "link", "reject")
    }
    outage_create = f"{plant}outages/"
    reminders = "/api/tenants/{tenant_id}/regions/{region_id}/reminders/"
    plain_conflicts = {
        ("/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/production-plan/", "post"),
        (outage_create, "post"),
        (reminders, "put"),
        (f"{reminders}preview/", "post"),
    }
    location = {"application/json": {"schema": {"$ref": "#/components/schemas/LocationRefusal"}}}
    located = {
        ("/api/tenants/{tenant_id}/sites/", "post"),
        ("/api/tenants/{tenant_id}/sites/location-check/", "post"),
        ("/api/tenants/{tenant_id}/regions/{region_id}/location-change-requests/", "post"),
    }
    assert schema["components"]["schemas"]["LocationRefusal"]["allOf"][0] == {
        "$ref": "#/components/schemas/Error"
    }
    for name in ("IncidentConflict", "OutageCandidateConflict", "PlantConflict"):
        assert schema["components"]["schemas"][name]["properties"].keys() == {
            "code",
            "message",
            "current",
        }
    for operation in candidate_reviews:
        assert "409" in documented[operation]
    assert documented[("/api/session/", "get")] == []
    assert documented[("/api/session/language/", "post")] == ["400", "403", "415"]
    assert documented[("/api/tenants/", "get")] == ["401", "404"]
    assert documented[("/api/tenants/{tenant_id}/members/", "get")] == ["401", "403"]
    assert documented[("/api/tenants/{tenant_id}/members/{user_id}/", "delete")] == [
        "401",
        "403",
        "404",
    ]
    assert documented[("/api/tenants/{tenant_id}/sites/", "post")] == [
        "400",
        "401",
        "403",
        "415",
        "429",
    ]
    assert documented[("/api/tenants/{tenant_id}/sites/location-check/", "post")] == [
        "400",
        "401",
        "403",
        "415",
        "429",
    ]
    for operation in ((reminders, "put"), (f"{reminders}preview/", "post")):
        assert documented[operation] == ["400", "401", "403", "404", "409", "415"]
    forecast = schema["paths"][
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/forecast/"
    ]["get"]
    refusals = ("400", "401", "403", "404", "429")
    assert sorted(forecast["responses"]) == ["200", *refusals, "default"]
    assert all(forecast["responses"][status]["content"] == error for status in refusals)
    for route, methods in schema["paths"].items():
        pattern = re.sub(r"\{(\w+)\}", r"<int:\1>", route.removeprefix("/"))
        for method, operation in methods.items():
            access, throttle = POLICIES[pattern][method.upper()]
            responses = operation["responses"]
            assert ("401" in responses) == (access != PUBLIC)
            assert ("403" in responses) == (method != "get" or access in {MEMBER, ADMIN})
            assert ("429" in responses) == (throttle is not None)
            if "requestBody" in operation:
                assert "415" in responses
            for status, response in responses.items():
                if status.startswith(("4", "5")) or status == "default":
                    if status == "409" and (route, method) in plain_conflicts:
                        assert response["content"] == error
                    elif status == "409" and (route, method) in candidate_reviews:
                        assert response["content"] == candidate_conflict
                    elif status == "409":
                        assert response["content"] in conflicts
                    elif status == "400" and (route, method) in located:
                        assert response["content"] == location
                    else:
                        assert response["content"] == error


def test_a_request_that_bypassed_the_url_resolver_is_refused() -> None:
    request = Request(APIRequestFactory().get("/api/session/"))
    assert not RoutePolicy().has_permission(request, APIView())


SUPPORT_DECISIONS = {
    TENANT + "change-requests/": {"GET": "inbox"},
    TENANT + "change-requests/<int:request_id>/": {"GET": "inbox"},
    TENANT + "change-requests/<int:request_id>/approve/": {"POST": "closed"},
    TENANT + "change-requests/<int:request_id>/reject/": {"POST": "closed"},
    TENANT + "change-requests/<int:request_id>/seen/": {"POST": "closed"},
    TENANT + "change-requests/seen/": {"POST": "closed"},
    TENANT + "change-requests/<int:request_id>/withdraw/": {"POST": "closed"},
    TENANT + "invitations/": {"GET": "members", "POST": "closed"},
    TENANT + "invitations/<int:invitation_id>/": {"DELETE": "closed"},
    TENANT + "invitations/<int:invitation_id>/resend/": {"POST": "closed"},
    TENANT + "members/": {"GET": "members"},
    TENANT + "members/<int:user_id>/": {"DELETE": "closed"},
    TENANT + "sites/": {"GET": "portfolio", "POST": "closed"},
    TENANT + "sites/location-check/": {"POST": "closed"},
    TENANT + "trash/regions/": {"GET": "trash"},
    REGION: {"DELETE": "closed"},
    REGION + "location-change-requests/": {"GET": "location", "POST": "closed"},
    REGION + "location-change-requests/<int:request_id>/withdraw/": {"POST": "closed"},
    REGION + "plants/": {"GET": "closed", "POST": "closed"},
    REGION + "reminders/": {"GET": "email", "PUT": "closed"},
    REGION + "reminders/preview/": {"POST": "closed"},
    REGION + "restore/": {"POST": "closed"},
    REGION + "resubmit/": {"POST": "closed"},
    PLANT: {"PUT": "closed"},
    PLANT + "capacity/": {"POST": "closed"},
    PLANT + "change-requests/incidents/": {"POST": "closed"},
    PLANT + "change-requests/production/": {"POST": "closed"},
    PLANT + "days/": {"GET": "closed"},
    PLANT + "forecast/": {"GET": "forecast"},
    PLANT + "outage-candidates/": {"GET": "outages"},
    PLANT + "outage-candidates/<int:candidate_id>/confirm/": {"POST": "closed"},
    PLANT + "outage-candidates/<int:candidate_id>/link/": {"POST": "closed"},
    PLANT + "outage-candidates/<int:candidate_id>/reject/": {"POST": "closed"},
    PLANT + "outages/": {"GET": "outages", "POST": "closed"},
    PLANT + "outages/<int:incident_id>/": {"PUT": "closed"},
    PLANT + "outages/<int:incident_id>/cancel/": {"POST": "closed"},
    PLANT + "outages/<int:incident_id>/resolve/": {"POST": "closed"},
    PLANT + "performance/": {"GET": "comparison"},
    PLANT + "performance/export/": {"GET": "closed"},
    PLANT + "production-plan/": {"POST": "closed"},
    PLANT + "production-source/": {"GET": "production"},
    PLANT + "production/": {"GET": "production"},
    PLANT + "production/changes/": {"POST": "closed"},
    PLANT + "production/preview/": {"POST": "closed"},
}


def test_every_tenant_method_has_an_explicit_support_decision() -> None:
    tenant_methods = {
        route: {
            method.upper()
            for method in view.http_method_names
            if method not in {"head", "options"} and hasattr(view, method)
        }
        for route, view in framework_views().items()
        if route.startswith(TENANT)
    }
    assert {route: set(methods) for route, methods in SUPPORT_DECISIONS.items()} == tenant_methods
    actual = {
        route: {method: rule.support or "closed" for method, rule in methods.items()}
        for route, methods in ROUTE_POLICIES.items()
        if route.startswith(TENANT)
    }
    assert actual == SUPPORT_DECISIONS
    assert {screen for methods in actual.values() for screen in methods.values()} == {
        "closed",
        "portfolio",
        "forecast",
        "comparison",
        "production",
        "outages",
        "location",
        "email",
        "inbox",
        "members",
        "trash",
    }


@pytest.mark.django_db(transaction=True)
def test_a_tenant_route_with_no_support_screen_is_closed_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system()
    client, visit = operator_in_visit(system.tenant)
    route = TENANT + "future-read/"
    policies = dict(ROUTE_POLICIES)
    policies[route] = {"GET": Policy(Access.MEMBER)}
    monkeypatch.setattr("pyracast.api.permissions.ROUTE_POLICIES", policies)
    urls = ModuleType("support_default_urlconf")
    vars(urls)["urlpatterns"] = [path(route, UnlistedView.as_view()), *get_resolver().url_patterns]
    url = concrete(route, {"tenant_id": system.tenant.pk})
    member = Client()
    member.force_login(system.member)
    with override_settings(ROOT_URLCONF=urls):
        assert member.get(url).status_code == 200
        response = client.get(url, headers=support_headers(client, visit))
        assert (response.status_code, response.json()["code"]) == (403, "permission_denied")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("route", "method"),
    [(route, method) for route, methods in SUPPORT_DECISIONS.items() for method in methods]
    + [(PLANT + "performance/export/", "HEAD")],
)
def test_support_visit_routes_are_read_only_and_bound_to_their_document(
    route: str,
    method: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system()
    plant = create_plant(
        system.member,
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), mounting_type="fixed", name="Plant"),
        Values(10, 10),
    )
    ids = {"tenant_id": system.tenant.pk, "region_id": system.region.pk, "plant_id": plant.pk}
    ids.update(
        dict.fromkeys(
            ("request_id", "invitation_id", "user_id", "incident_id", "candidate_id"),
            999999,
        )
    )
    url = concrete(route, ids)
    if route.endswith("/forecast/"):
        url += f"?date={timezone.localdate(timezone=ZoneInfo(system.region.timezone))}"
    client, visit = operator_in_visit(system.tenant)
    headers = support_headers(client, visit)

    def call(actor: Client, current: dict[str, str]) -> tuple[int, str | None]:
        response = actor.generic(
            method, url, b"{}", content_type="application/json", headers=current
        )
        code = response.json()["code"] if method != "HEAD" and response.status_code >= 400 else None
        return response.status_code, code

    denied = (403, None if method == "HEAD" else "permission_denied")
    ended = (403, None if method == "HEAD" else "support_ended")
    decision = SUPPORT_DECISIONS[route]["GET" if method == "HEAD" else method]
    assert call(client, headers) == (denied if decision == "closed" else ANSWERS[route][method])
    second = operator_session(visit.user)
    assert call(second, support_headers(second, visit)) == ended
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: visit.ends_at)
        assert call(client, headers) == ended
    assert call(client, headers) == ended

    other = Tenant.objects.create(name="Another workspace")
    assert client.post(open_path(other), {"reason": "Open another workspace"}).status_code == 303
    current = visits().objects.get(user=visit.user, closed_at__isnull=True)
    assert call(client, support_headers(client, current)) == ended
    assert (
        client.post(
            "/api/session/support/end/",
            {},
            content_type="application/json",
            headers=support_headers(client, current),
        ).status_code
        == 204
    )
    assert client.post(open_path(system.tenant), {"reason": "Reopen workspace"}).status_code == 303
    current = visits().objects.get(user=visit.user, closed_at__isnull=True)
    assert (
        client.post(
            "/api/session/support/end/",
            {},
            content_type="application/json",
            headers=support_headers(client, current),
        ).status_code
        == 204
    )
    assert call(client, support_headers(client, current)) == ended

    if method != "HEAD":
        access = POLICIES[route][method][0]
        assert call(client, {}) == REFUSALS[access]["platform_admin"]
