import socket
from datetime import date

import pytest

from pyracast.accounts.models import Membership, Tenant, WorkspaceInvitation, WorkspaceRole
from pyracast.plants.models import Plant
from tests.support.browser import (
    Gateway,
    run_spec,
    seed_accounts,
    seed_forecast_days,
    seed_other_workspace,
)
from tests.support.hosted_weather import refuse_socket
from tests.support.weather_loads import WeatherScenario, history_load
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
TCP_CONNECT = socket.socket.connect


def test_a_platform_administrator_creates_a_workspace_with_a_plant_and_manages_members(
    web_gateway: Gateway,
) -> None:
    accounts = seed_accounts()
    seed_forecast_days(accounts.system)
    other = seed_other_workspace()

    run_spec(
        "admin-workspaces.spec.ts",
        web_gateway,
        BROWSER_CONSOLE_EMAIL=accounts.console.email,
        BROWSER_ADMIN_PASSWORD=accounts.password,
        BROWSER_CONSOLE_RECOVERY_CODES=accounts.console_codes,
        BROWSER_OTHER_TENANT=str(other.tenant.pk),
        BROWSER_REMOVABLE_MEMBER=other.removable.email,
    )

    console_tenant = Tenant.objects.get(name="Browser console customer")
    owner_invitation = WorkspaceInvitation.objects.get(tenant=console_tenant)
    assert (owner_invitation.email, owner_invitation.role, owner_invitation.created_by) == (
        "browser-owner@example.test",
        WorkspaceRole.ADMIN,
        accounts.console,
    )
    console_plant = Plant.objects.select_related("submission").get(region__tenant=console_tenant)
    assert console_plant.name == "Browser console plant"
    assert (console_plant.region.latitude, console_plant.region.longitude) == (41.0082, 28.9784)
    assert (
        console_plant.submission.production_start,
        console_plant.submission.eic,
        console_plant.submission.mounting_type,
    ) == (
        date(2025, 10, 23),
        "48W0000000001234",
        "fixed",
    )
    assert not Membership.objects.filter(user=other.removable).exists()
    invited_viewer = WorkspaceInvitation.objects.get(
        tenant=other.tenant, email="browser-viewer@example.test"
    )
    assert invited_viewer.role == WorkspaceRole.VIEWER


def test_weather_history_preparation_reflows_in_both_languages(
    web_gateway: Gateway, weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    accounts = seed_accounts()
    plant = weather.plant("Weather history plant")
    weather.connect(plant)
    assert 'id="weather-history"' in weather.page(plant)
    history_load(plant, "stopped", calls=6, failures=6, stop_reason="provider_unavailable")

    def connect_to_gateway(sock: socket.socket, address: tuple[str, int]) -> None:
        if address[0] != "127.0.0.1":
            refuse_socket()
        TCP_CONNECT(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect_to_gateway)
    run_spec(
        "weather-history.spec.ts",
        web_gateway,
        BROWSER_CONSOLE_EMAIL=accounts.console.email,
        BROWSER_ADMIN_PASSWORD=accounts.password,
        BROWSER_CONSOLE_RECOVERY_CODES=accounts.console_codes,
        BROWSER_WEATHER_REGION=str(plant.region_id),
    )
