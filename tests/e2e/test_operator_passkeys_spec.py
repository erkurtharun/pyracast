import pytest
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes

from pyracast.accounts.models import SupportVisit, Tenant
from pyracast.notifications.models import NotificationSettings
from tests.support.account_sessions import account, with_totp
from tests.support.auth_lifecycle import PASSWORD
from tests.support.browser import Gateway, live_settings, run_spec

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


def test_an_operator_uses_passkeys_in_the_console_under_csp(web_gateway: Gateway) -> None:
    operator = account("operator")
    operator.is_staff = operator.is_superuser = True
    operator.save(update_fields=["is_staff", "is_superuser"])
    with_totp(operator)
    codes = RecoveryCodes.activate(operator).generate_codes()
    tenant = Tenant.objects.create(name="Support workspace")
    NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 5})
    origin = f"http://localhost:{web_gateway.server_port}"
    with live_settings(origin):
        run_spec(
            "operator-passkeys.spec.ts",
            web_gateway,
            origin=origin,
            BROWSER_OPERATOR_EMAIL=operator.email,
            BROWSER_OPERATOR_PASSWORD=PASSWORD,
            BROWSER_OPERATOR_CODES=",".join(codes[:2]),
            BROWSER_OPERATOR_TENANT=str(tenant.pk),
        )
    assert list(Authenticator.objects.filter(user=operator).values_list("type", flat=True)) == [
        "webauthn"
    ]
    assert NotificationSettings.objects.get().max_recipients == 6
    assert (
        SupportVisit.objects.get(user=operator, tenant_id=tenant.pk).reason == "Check the forecast"
    )
