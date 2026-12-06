from __future__ import annotations

from dataclasses import dataclass
from typing import cast

from django.contrib.auth.models import AnonymousUser, User
from django.db.models import Q, QuerySet
from django.http import HttpRequest
from django.utils import timezone

from pyracast.accounts import support
from pyracast.accounts.models import (
    Membership,
    SupportClosing,
    SupportScreen,
    SupportVisit,
    Tenant,
    WorkspaceRole,
)
from pyracast.accounts.security import has_mfa_evidence
from pyracast.errors import ErrorCode, ForbiddenError


def active_membership(user_id: int, tenant_id: int) -> Membership | None:
    return Membership.objects.filter(
        tenant_id=tenant_id, user_id=user_id, user__is_active=True
    ).first()


@dataclass(frozen=True)
class Member:
    membership: Membership


@dataclass(frozen=True)
class Support:
    visit: SupportVisit


type WorkspaceAccess = Member | Support


@dataclass(frozen=True)
class Reader:
    tenant_id: int
    administrator: bool
    membership: Membership | None

    @classmethod
    def for_member(cls, membership: Membership) -> Reader:
        return cls(membership.tenant_id, membership.role == WorkspaceRole.ADMIN, membership)


class WorkspaceRequest(HttpRequest):
    workspace_access: WorkspaceAccess


def access_of(request: HttpRequest) -> WorkspaceAccess:
    return cast(WorkspaceRequest, request).workspace_access


def workspace_access(
    request: HttpRequest, tenant_id: int, *, screen: SupportScreen | None
) -> WorkspaceAccess:
    if support.VISIT_HEADER not in request.headers:
        membership = active_membership(cast(User, request.user).pk, tenant_id)
        if membership is None:
            raise ForbiddenError(ErrorCode.MEMBERSHIP_REQUIRED)
        return Member(membership)
    visit = support.named_visit(request, tenant_id)
    if visit is None:
        raise ForbiddenError(ErrorCode.SUPPORT_ENDED)
    if visit.ends_at <= timezone.now():
        support.close(visit, SupportClosing.EXPIRED, request=request)
        raise ForbiddenError(ErrorCode.SUPPORT_ENDED)
    if not has_platform_admin_session(request):
        support.close(visit, SupportClosing.REVOKED, request=request)
        raise ForbiddenError(ErrorCode.SUPPORT_ENDED)
    if screen is None:
        raise ForbiddenError(ErrorCode.PERMISSION_DENIED)
    return Support(visit)


def confirm_access(access: WorkspaceAccess, tenant_id: int) -> Reader:
    if isinstance(access, Member):
        membership = active_membership(access.membership.user_id, tenant_id)
        if membership is None:
            raise ForbiddenError(ErrorCode.MEMBERSHIP_REQUIRED)
        return Reader.for_member(membership)
    if not SupportVisit.objects.filter(
        pk=access.visit.pk, tenant_id=tenant_id, closed_at__isnull=True, ends_at__gt=timezone.now()
    ).exists():
        raise ForbiddenError(ErrorCode.SUPPORT_ENDED)
    return Reader(tenant_id, True, None)


def tenant_membership(
    actor: User, tenant_id: int, *, role: str | None = None, lock: bool = False
) -> Membership:
    membership = active_membership(actor.pk, tenant_id)
    if membership is not None and lock:
        # Writers hold the tenant row so administrator reassignment cannot interleave; the
        # membership is read again under that lock, and outsiders never queue for it.
        Tenant.objects.select_for_update().get(pk=tenant_id)
        membership = active_membership(actor.pk, tenant_id)
    if membership is None:
        raise ForbiddenError(ErrorCode.MEMBERSHIP_REQUIRED)
    if role == WorkspaceRole.ADMIN and membership.role != role:
        raise ForbiddenError(ErrorCode.WORKSPACE_ADMIN_REQUIRED)
    if role == WorkspaceRole.VIEWER and membership.role != role:
        raise ForbiddenError(ErrorCode.ADMIN_EDITS_DIRECTLY)
    return membership


def is_platform_admin(user: User | AnonymousUser) -> bool:
    return bool(user.is_active and user.is_staff and user.is_superuser)


def requires_admin_mfa(user: User | AnonymousUser) -> bool:
    return bool(user.is_staff or user.is_superuser)


def platform_accounts() -> QuerySet[User]:
    return User.objects.filter(Q(is_staff=True) | Q(is_superuser=True))


def has_platform_admin_session(request: HttpRequest) -> bool:
    return is_platform_admin(request.user) and has_mfa_evidence(request)


def require_platform_admin(actor: User) -> None:
    if not is_platform_admin(actor):
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)


def authorize_workspace_admin(
    actor: User, tenant_id: int, *, platform: bool = False, lock: bool = True
) -> None:
    # Console and operator commands pass `platform`; tenant API writers use membership.
    if not platform:
        tenant_membership(actor, tenant_id, role=WorkspaceRole.ADMIN, lock=lock)
        return
    require_platform_admin(actor)
    if lock:
        Tenant.objects.select_for_update().get(pk=tenant_id)
