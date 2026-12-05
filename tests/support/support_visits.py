from __future__ import annotations

from typing import TYPE_CHECKING, cast

from allauth.mfa.models import Authenticator
from django.apps import apps
from django.contrib.auth.models import User
from django.test import Client

from pyracast.accounts.models import Tenant
from pyracast.accounts.session_tag import TAG
from tests.support.api import verified_admin
from tests.support.step_up import with_proof

if TYPE_CHECKING:
    from pyracast.accounts.models import SupportRead, SupportVisit


def visits() -> type[SupportVisit]:
    return cast("type[SupportVisit]", apps.get_model("accounts", "SupportVisit"))


def reads() -> type[SupportRead]:
    return cast("type[SupportRead]", apps.get_model("accounts", "SupportRead"))


def open_path(tenant: Tenant) -> str:
    return f"/admin/workspaces/{tenant.pk}/open/"


def operator_in_visit(tenant: Tenant) -> tuple[Client, SupportVisit]:
    client, operator = verified_admin()
    response = client.post(open_path(tenant), {"reason": "Ticket 12"})
    assert response.status_code == 303
    return client, visits().objects.get(user=operator, tenant_id=tenant.pk)


def operator_session(operator: User) -> Client:
    client = Client()
    client.force_login(operator)
    factor = Authenticator.objects.get(user=operator, type=Authenticator.Type.TOTP)
    with_proof(client, operator, "mfa", age=0, reauthenticated=True, type=factor.type, id=factor.pk)
    return client


def support_headers(client: Client, visit: SupportVisit) -> dict[str, str]:
    return {"X-Session-Tag": client.session[TAG], "X-Support-Visit": str(visit.pk)}
