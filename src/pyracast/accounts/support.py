from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from typing import cast

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, HttpRequest
from django.utils import timezone

from pyracast.accounts import authorization, session_tag
from pyracast.accounts.audit import SecurityEvent, record_security_event
from pyracast.accounts.models import (
    SupportClosing,
    SupportRead,
    SupportScreen,
    SupportVisit,
    Tenant,
)
from pyracast.accounts.security import has_mfa_evidence

VISIT_LENGTH = timedelta(minutes=30)
VISIT_HEADER = "X-Support-Visit"


@dataclass(frozen=True)
class ReadTarget:
    visit: SupportVisit
    screen: SupportScreen
    site_id: int | None


class VisitRequest(HttpRequest):
    support_read: ReadTarget


def _tag_digest(tag: str) -> str:
    return sha256(tag.encode()).hexdigest()


def session_digest(request: HttpRequest) -> str | None:
    tag = request.session.get(session_tag.TAG)
    return _tag_digest(tag) if isinstance(tag, str) else None


def session_visit(request: HttpRequest) -> SupportVisit | None:
    if not request.user.is_authenticated or (digest := session_digest(request)) is None:
        return None
    return SupportVisit.objects.filter(
        user_id=request.user.pk, session_digest=digest, closed_at__isnull=True
    ).first()


def current_visit(request: HttpRequest) -> SupportVisit | None:
    if not authorization.has_platform_admin_session(request):
        return None
    visit = session_visit(request)
    if visit is None or visit.ends_at <= timezone.now():
        return None
    return (
        None
        if authorization.active_membership(cast(User, request.user).pk, visit.tenant_id)
        else visit
    )


def named_visit(request: HttpRequest, tenant_id: int | None = None) -> SupportVisit | None:
    value = request.headers.get(VISIT_HEADER, "")
    tag = request.headers.get(session_tag.HEADER)
    if (
        not value
        or len(value) > 19
        or not value.isascii()
        or not value.isdecimal()
        or tag is None
        or tag != request.session.get(session_tag.TAG)
    ):
        return None
    visit = session_visit(request)
    if visit is None or visit.pk != int(value):
        return None
    return visit if tenant_id is None or visit.tenant_id == tenant_id else None


def close(
    visit: SupportVisit, closing: SupportClosing, *, request: HttpRequest | None = None
) -> None:
    now = timezone.now()
    if closing == SupportClosing.EXPIRED or now >= visit.ends_at:
        now, closing = visit.ends_at, SupportClosing.EXPIRED
    changed = SupportVisit.objects.filter(pk=visit.pk, closed_at__isnull=True).update(
        closed_at=max(now, visit.started_at), closing=closing
    )
    if changed:
        record_security_event(
            SecurityEvent.SUPPORT_CLOSED,
            request=request,
            user_id=visit.user_id,
            tenant_id=visit.tenant_id,
            target_id=visit.pk,
            reason=closing,
        )


@transaction.atomic
def open_visit(request: HttpRequest, tenant_id: int, reason: str) -> SupportVisit | None:
    actor = User.objects.select_for_update().filter(pk=cast(User, request.user).pk).first()
    if actor is None or not authorization.is_platform_admin(actor):
        raise PermissionDenied
    if not has_mfa_evidence(request):
        raise PermissionDenied
    tenant = Tenant.objects.filter(pk=tenant_id).first()
    if tenant is None:
        raise Http404
    if authorization.active_membership(actor.pk, tenant_id) is not None:
        return None
    tag = cast(str, session_tag.session_tag(request))
    digest = _tag_digest(tag)
    previous = SupportVisit.objects.filter(user=actor, closed_at__isnull=True).first()
    now = timezone.now()
    if previous is not None:
        if (
            previous.tenant_id == tenant_id
            and previous.session_digest == digest
            and previous.ends_at > now
        ):
            return previous
        close(previous, SupportClosing.REPLACED, request=request)
    visit = SupportVisit.objects.create(
        user=actor,
        tenant_id=tenant_id,
        workspace=tenant.name,
        reason=reason,
        session_digest=digest,
        started_at=now,
        ends_at=now + VISIT_LENGTH,
    )
    record_security_event(
        SecurityEvent.SUPPORT_ENTERED,
        request=request,
        user_id=actor.pk,
        tenant_id=tenant_id,
        target_id=visit.pk,
    )
    return visit


@transaction.atomic
def record_read(request: HttpRequest) -> bool:
    target = cast(VisitRequest, request).support_read
    visit = target.visit
    actor = User.objects.select_for_update().get(pk=visit.user_id)
    revoked = not authorization.is_platform_admin(actor) or not has_mfa_evidence(request)
    open_visit = (
        SupportVisit.objects.select_for_update().filter(pk=visit.pk, closed_at__isnull=True).first()
    )
    if open_visit is None:
        return False
    now = timezone.now()
    if open_visit.ends_at <= now:
        close(open_visit, SupportClosing.EXPIRED, request=request)
        return False
    if authorization.active_membership(actor.pk, visit.tenant_id) is not None:
        close(open_visit, SupportClosing.JOINED, request=request)
        return False
    if revoked:
        close(open_visit, SupportClosing.REVOKED, request=request)
        return False
    _, created = SupportRead.objects.get_or_create(
        visit=visit,
        screen=target.screen,
        site_id=target.site_id,
        defaults={"read_at": now},
    )
    if created:
        record_security_event(
            SecurityEvent.SUPPORT_READ,
            request=request,
            user_id=visit.user_id,
            tenant_id=visit.tenant_id,
            target_id=visit.pk,
            view=target.screen,
            site_id=target.site_id,
        )
    return True
