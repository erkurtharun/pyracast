import pytest

from tests.support.browser import (
    Gateway,
    run_spec,
    seed_accounts,
    seed_forecast_days,
    seed_other_workspace,
)

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


def test_a_support_visit_opens_forecast_and_leaves_from_the_console(web_gateway: Gateway) -> None:
    accounts = seed_accounts()
    seed_forecast_days(accounts.system)
    other = seed_other_workspace()
    run_spec(
        "support-visit.spec.ts",
        web_gateway,
        BROWSER_CONSOLE_EMAIL=accounts.console.email,
        BROWSER_ADMIN_PASSWORD=accounts.password,
        BROWSER_CONSOLE_RECOVERY_CODES=accounts.console_codes,
        BROWSER_SUPPORT_TENANT=str(accounts.system.tenant.pk),
        BROWSER_SUPPORT_OTHER=str(other.tenant.pk),
    )
