from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, cast

from django.urls import ResolverMatch
from rest_framework.exceptions import MethodNotAllowed
from rest_framework.permissions import BasePermission
from rest_framework.request import Request

from pyracast.accounts.authorization import (
    Support,
    WorkspaceRequest,
    authorize,
    workspace_access,
)
from pyracast.accounts.models import WorkspaceRole
from pyracast.accounts.support import ReadTarget, VisitRequest
from pyracast.errors import ErrorCode, ForbiddenError

if TYPE_CHECKING:
    from rest_framework.views import APIView


class Access(StrEnum):
    PUBLIC = "public"
    ACCOUNT = "account"
    MEMBER = "member"
    ADMIN = "admin"
    # A member acting for themself: no one else, not even a support visit, acts in their name.
    PERSONAL = "personal"


class Throttle(StrEnum):
    FORECAST = "forecast"
    DAYS = "days"
    PRODUCTION_IMPORT = "production_import"
    SUBMISSION = "submission"
    INVITATION = "invitation"


@dataclass(frozen=True)
class Policy:
    access: Access
    throttle: Throttle | None = None


TENANT = "api/tenants/<int:tenant_id>/"
REGION = TENANT + "regions/<int:region_id>/"
PLANT = REGION + "plants/<int:plant_id>/"
PUBLIC = Policy(Access.PUBLIC)
ACCOUNT = Policy(Access.ACCOUNT)
MEMBER = Policy(Access.MEMBER)
ADMIN = Policy(Access.ADMIN)
PERSONAL = Policy(Access.PERSONAL)
READ_METHODS = frozenset({"GET", "HEAD"})

# Keys are Django route patterns; a framework view whose route or method is missing is refused.
ROUTE_POLICIES: Mapping[str, Mapping[str, Policy]] = {
    "api/csp-reports/": {"POST": PUBLIC},
    "api/session/": {"GET": PUBLIC},
    "api/session/language/": {"POST": PUBLIC},
    "api/session/support/end/": {"POST": ACCOUNT},
    "api/tenants/": {"GET": ACCOUNT},
    "api/invitations/accept/": {"POST": Policy(Access.ACCOUNT, Throttle.SUBMISSION)},
    "api/invitations/preview/": {"POST": Policy(Access.PUBLIC, Throttle.INVITATION)},
    TENANT + "change-requests/": {"GET": MEMBER},
    TENANT + "change-requests/<int:request_id>/": {"GET": MEMBER},
    TENANT + "change-requests/<int:request_id>/approve/": {"POST": ADMIN},
    TENANT + "change-requests/<int:request_id>/reject/": {"POST": ADMIN},
    TENANT + "change-requests/<int:request_id>/seen/": {"POST": PERSONAL},
    TENANT + "change-requests/seen/": {"POST": PERSONAL},
    TENANT + "change-requests/<int:request_id>/withdraw/": {"POST": PERSONAL},
    TENANT + "invitations/": {
        "GET": ADMIN,
        "POST": ADMIN,
    },
    TENANT + "invitations/<int:invitation_id>/": {"DELETE": ADMIN},
    TENANT + "invitations/<int:invitation_id>/resend/": {"POST": ADMIN},
    TENANT + "members/": {"GET": ADMIN},
    TENANT + "members/<int:user_id>/": {"DELETE": ADMIN},
    TENANT + "sites/": {
        "GET": MEMBER,
        "POST": Policy(Access.ADMIN, Throttle.SUBMISSION),
    },
    TENANT + "sites/location-check/": {"POST": Policy(Access.ADMIN, Throttle.SUBMISSION)},
    TENANT + "trash/regions/": {"GET": ADMIN},
    REGION: {"DELETE": ADMIN},
    REGION + "location-change-requests/": {
        "GET": MEMBER,
        "POST": Policy(Access.ADMIN, Throttle.SUBMISSION),
    },
    REGION + "location-change-requests/<int:request_id>/withdraw/": {"POST": ADMIN},
    REGION + "plants/": {"GET": MEMBER, "POST": ADMIN},
    REGION + "reminders/": {
        "GET": MEMBER,
        "PUT": ADMIN,
    },
    REGION + "reminders/preview/": {"POST": ADMIN},
    REGION + "restore/": {"POST": Policy(Access.ADMIN, Throttle.SUBMISSION)},
    REGION + "resubmit/": {"POST": Policy(Access.ADMIN, Throttle.SUBMISSION)},
    PLANT: {"PUT": ADMIN},
    PLANT + "capacity/": {"POST": ADMIN},
    PLANT + "change-requests/incidents/": {"POST": Policy(Access.PERSONAL, Throttle.SUBMISSION)},
    PLANT + "change-requests/production/": {
        "POST": Policy(Access.PERSONAL, Throttle.PRODUCTION_IMPORT)
    },
    PLANT + "days/": {"GET": Policy(Access.MEMBER, Throttle.DAYS)},
    PLANT + "forecast/": {
        "GET": Policy(Access.MEMBER, Throttle.FORECAST),
    },
    PLANT + "outage-candidates/": {"GET": MEMBER},
    PLANT + "outage-candidates/<int:candidate_id>/confirm/": {"POST": ADMIN},
    PLANT + "outage-candidates/<int:candidate_id>/link/": {"POST": ADMIN},
    PLANT + "outage-candidates/<int:candidate_id>/reject/": {"POST": ADMIN},
    PLANT + "outages/": {
        "GET": MEMBER,
        "POST": ADMIN,
    },
    PLANT + "outages/<int:incident_id>/": {"PUT": ADMIN},
    PLANT + "outages/<int:incident_id>/cancel/": {"POST": ADMIN},
    PLANT + "outages/<int:incident_id>/resolve/": {"POST": ADMIN},
    PLANT + "performance/": {
        "GET": Policy(Access.MEMBER, Throttle.FORECAST),
    },
    PLANT + "performance/export/": {"GET": Policy(Access.MEMBER, Throttle.FORECAST)},
    PLANT + "production-plan/": {"POST": Policy(Access.ADMIN, Throttle.PRODUCTION_IMPORT)},
    PLANT + "production-source/": {"GET": MEMBER},
    PLANT + "production/": {"GET": MEMBER},
    PLANT + "production/changes/": {"POST": Policy(Access.ADMIN, Throttle.PRODUCTION_IMPORT)},
    PLANT + "production/preview/": {"POST": Policy(Access.ADMIN, Throttle.PRODUCTION_IMPORT)},
}


def route_policy(request: Request) -> Policy | None:
    """The policy of the request's route and method; raises 405 for a method the route lacks."""
    match = request.resolver_match
    methods = ROUTE_POLICIES.get(match.route) if match is not None else None
    if methods is None:
        return None
    method = cast(str, request.method)
    policy = methods.get("GET" if method == "HEAD" else method)
    if policy is None:
        raise MethodNotAllowed(method)
    return policy


def resource_of(route: str) -> str:
    """The route without its workspace or API prefix, its ids and its final slash."""
    relative = route.removeprefix(TENANT).removeprefix("api/")
    return "/".join(part for part in relative.split("/") if part and not part.startswith("<"))


def _admit_visit(request: Request, policy: Policy, access: Support, region_id: int | None) -> None:
    # A visit reads as the workspace's administrator; it changes nothing and acts for no one.
    if policy.access == Access.PERSONAL or request.method not in READ_METHODS:
        raise ForbiddenError(ErrorCode.PERMISSION_DENIED)
    route = cast(ResolverMatch, request.resolver_match).route
    cast(VisitRequest, request._request).support_read = ReadTarget(
        access.visit, resource_of(route), region_id
    )


class RoutePolicy(BasePermission):
    def has_permission(self, request: Request, view: APIView) -> bool:
        policy = route_policy(request)
        if policy is None or not (policy.access == Access.PUBLIC or request.user.is_authenticated):
            return False
        if policy.access in {Access.PUBLIC, Access.ACCOUNT}:
            return True
        http = cast(WorkspaceRequest, request._request)
        tenant_id = view.kwargs["tenant_id"]
        access = workspace_access(http, tenant_id)
        if isinstance(access, Support):
            _admit_visit(request, policy, access, view.kwargs.get("region_id"))
        else:
            role = WorkspaceRole.ADMIN if policy.access == Access.ADMIN else None
            authorize(access, tenant_id, role=role)
        http.workspace_access = access
        return True
