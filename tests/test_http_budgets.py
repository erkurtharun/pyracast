from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta

import pytest
from django.db import connections
from django.test import Client
from django.urls import URLPattern, URLResolver, get_resolver

from pyracast.forecasts.schedule import configure_schedule
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.regions.operations import submit_region
from tests.support.budgets import (
    assert_scale_invariant,
    captured_statements,
    count_queries,
    query_budget,
)
from tests.support.domain import NOW, System
from tests.support.notifications import freeze
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

DAY = NOW.date().isoformat()
PLANT = "api/tenants/<int:tenant_id>/regions/<int:region_id>/plants/<int:plant_id>/"
REGION = "api/tenants/<int:tenant_id>/regions/<int:region_id>/"

POLLED = {
    "api/tenants/": ("", 18),
    "api/tenants/<int:tenant_id>/sites/": ("", 19),
    "api/tenants/<int:tenant_id>/change-requests/": ("scope=pending&plant_id={plant}", 19),
    f"{REGION}collection-schedule/": ("", 12),
    f"{REGION}plants/": ("", 19),
    f"{PLANT}forecast/": (f"date={DAY}&resolution_minutes=60", 19),
    f"{PLANT}production/": (f"start_date={DAY}&end_date={DAY}&native_intervals=true", 31),
}
NOT_POLLED = frozenset(
    {
        "api/tenants/<int:tenant_id>/change-requests/<int:request_id>/",
        "api/tenants/<int:tenant_id>/members/",
        "api/tenants/<int:tenant_id>/invitations/",
        "api/tenants/<int:tenant_id>/trash/regions/",
        f"{REGION}location-change-requests/",
        f"{REGION}reminders/",
        f"{PLANT}days/",
        f"{PLANT}outages/",
        f"{PLANT}production-source/",
        f"{PLANT}performance/",
    }
)


def _routes(patterns: list[URLPattern | URLResolver], prefix: str = "") -> Iterator[str]:
    for pattern in patterns:
        route = prefix + str(pattern.pattern)
        if isinstance(pattern, URLResolver):
            yield from _routes(pattern.url_patterns, route)
        elif hasattr(getattr(pattern.callback, "view_class", None), "get"):
            yield route


@pytest.mark.parametrize("alias", ["default", "auth_cache"])
def test_statements_through_every_connection_count_against_the_budget(alias: str) -> None:
    with (
        pytest.raises(AssertionError, match="1 queries exceed the budget of 0"),
        query_budget(0),
        connections[alias].cursor() as cursor,
    ):
        cursor.execute("SELECT 1")


def test_every_tenant_read_route_is_classified_as_polled_or_not() -> None:
    reads = {route for route in _routes(get_resolver().url_patterns) if "tenants/" in route}

    assert reads == set(POLLED) | NOT_POLLED
    assert not set(POLLED) & NOT_POLLED


@dataclass(frozen=True)
class Workspace:
    client: Client
    system: System
    plant_id: int

    def url(self, route: str, query: str) -> str:
        path = (
            route.replace("<int:tenant_id>", str(self.system.tenant.pk))
            .replace("<int:region_id>", str(self.system.region.pk))
            .replace("<int:plant_id>", str(self.plant_id))
        )
        return f"/{path}?{query.format(plant=self.plant_id)}"


@pytest.fixture
def workspace(monkeypatch: pytest.MonkeyPatch) -> Workspace:
    system, plant = make_plant(monkeypatch)
    client = Client()
    client.force_login(system.member)
    return Workspace(client, system, plant.pk)


@pytest.mark.parametrize("route", sorted(POLLED))
def test_polled_reads_stay_within_their_statement_budget(workspace: Workspace, route: str) -> None:
    query, ceiling = POLLED[route]
    url = workspace.url(route, query)
    workspace.client.get(url)

    with query_budget(ceiling) as captured:
        response = workspace.client.get(url)

    assert response.status_code == 200, response.content
    assert not [statement for statement in captured if "FOR UPDATE" in statement]
    if route == f"{PLANT}forecast/":
        assert not [sql for sql in captured if 'FROM "plants_publishedseries"' in sql]


def test_an_empty_past_automatic_forecast_has_one_additional_statement(
    workspace: Workspace,
) -> None:
    route = f"{PLANT}forecast/"
    past = (NOW.date() - timedelta(days=4)).isoformat()
    today_url = workspace.url(route, f"date={DAY}&resolution_minutes=60")
    past_url = workspace.url(route, f"date={past}&resolution_minutes=60")
    workspace.client.get(today_url)
    today_count = count_queries(lambda: workspace.client.get(today_url))

    with query_budget(today_count + 1) as statements:
        response = workspace.client.get(past_url)

    assert response.status_code == 200, response.content
    assert len(statements) == today_count + 1


def test_a_saved_collection_schedule_reads_as_many_statements_as_the_default_one(
    workspace: Workspace,
) -> None:
    system = workspace.system
    query, ceiling = POLLED[f"{REGION}collection-schedule/"]
    url = workspace.url(f"{REGION}collection-schedule/", query)
    default = count_queries(lambda: workspace.client.get(url))
    configure_schedule(
        system.member,
        system.tenant.pk,
        system.region.pk,
        enabled=True,
        times=["09:00", "15:00"],
        now=NOW,
    )
    workspace.client.get(url)

    with query_budget(default) as statements:
        response = workspace.client.get(url)

    assert response.status_code == 200, response.content
    assert response.json()["times"] == ["09:00", "15:00"]
    assert len(statements) == default <= ceiling
    assert not any(
        column in statement
        for statement in statements
        for column in (
            "connections_provideraccount",
            "forecasts_collectionjob",
            "forecasts_forecastsnapshot",
            "forecasts_requestattempt",
            "validated_credential_revision",
        )
    )


def test_site_list_reads_do_not_grow_with_the_number_of_sites(workspace: Workspace) -> None:
    system = workspace.system
    added = 0

    def seed(count: int) -> None:
        nonlocal added
        for _ in range(count):
            added += 1
            submit_region(
                system.member,
                system.tenant.pk,
                name=f"Site {added}",
                latitude=41 + added / 10,
                longitude=30,
                timezone="Europe/Istanbul",
            )

    url = workspace.url("api/tenants/<int:tenant_id>/sites/", "")
    assert_scale_invariant(seed, lambda: workspace.client.get(url), small=1, large=4)


@pytest.mark.parametrize("times", [["09:00"], ["10:00"]], ids=["unchanged", "changed"])
def test_schedule_save_reads_the_plant_and_approved_binding_once(
    workspace: Workspace, times: list[str]
) -> None:
    system = workspace.system
    configure_schedule(
        system.member, system.tenant.pk, system.region.pk, enabled=True, times=["09:00"], now=NOW
    )
    url = workspace.url(f"{REGION}collection-schedule/", "")
    workspace.client.get(url)

    with captured_statements() as statements:
        response = workspace.client.put(
            url, {"enabled": True, "times": times}, content_type="application/json"
        )

    assert response.status_code == 200, response.content
    assert response.json()["times"] == times
    projections = [sql.partition(" FROM ")[0] for sql in statements if sql.startswith("SELECT")]
    reads = {
        table: sum(f'"{table}".' in projection for projection in projections)
        for table in ("regions_region", "connections_sitebinding")
    }
    assert reads == {"regions_region": 1, "connections_sitebinding": 1}


def test_reminder_settings_reads_do_not_grow_with_delivery_recipients(workspace: Workspace) -> None:
    system = workspace.system
    schedule = ReminderSchedule.objects.create(region=system.region, effective_from=NOW)
    url = workspace.url(f"{REGION}reminders/", "")
    slots = iter(NOW - timedelta(days=day) for day in range(4))
    seeded = 0

    def seed(count: int) -> None:
        nonlocal seeded
        for _ in range(count):
            slot = next(slots)
            delivery = NotificationDelivery.objects.create(
                schedule=schedule,
                binding=system.binding,
                scheduled_for=slot,
                available_at=slot,
                preparation_deadline=slot,
            )
            freeze(delivery, ["recipient@example.com"])
        seeded += count

    def read() -> object:
        response = workspace.client.get(url)
        assert response.status_code == 200, response.content
        assert [row["recipient_count"] for row in response.json()["deliveries"]] == [1] * seeded
        return response

    assert_scale_invariant(seed, read, small=1, large=4)
