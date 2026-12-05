from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from django.test import Client
from django.utils import timezone

from pyracast.plants.models import Plant, PlantConfiguration, PlantMethodFacts
from tests.support.domain import System
from tests.support.method_issues import neutral_plant

MORNING = datetime(2026, 12, 10, 5, 40, tzinfo=UTC)
TODAY = MORNING.date()
EARLIEST = date(2025, 10, 23)
STEP = date(2026, 3, 8)
HISTORY = date(2025, 11, 1)
PLANNED = date(2027, 1, 1)


def period(day: date, export: float, panels: float) -> dict[str, Any]:
    return {"first_day": day.isoformat(), "export_limit_mw": export, "dc_capacity_mw": panels}


FIRST = period(EARLIEST, 93.01, 121.08)
SECOND = period(STEP, 100, 130.48)
FUTURE = period(PLANNED, 100, 140)


def record_facts(
    system: System,
    plant: Plant,
    periods: list[dict[str, Any]],
    *,
    revision: int = 1,
    recorded_at: datetime = MORNING - timedelta(days=4),
) -> PlantMethodFacts:
    return PlantMethodFacts.objects.create(
        plant=plant,
        revision=revision,
        recorded_at=recorded_at,
        altitude_m=1000,
        history_from=HISTORY,
        actor=system.admin,
        reason="Record the site's calculation details",
        facts=[
            {
                "first_day": row["first_day"],
                "export_limit_mw": row["export_limit_mw"],
                "dc_mw": row["dc_capacity_mw"],
            }
            for row in periods
        ],
    )


@dataclass(frozen=True)
class CapacitySite:
    system: System
    plant: Plant
    facts: PlantMethodFacts
    client: Client

    @property
    def tenant_url(self) -> str:
        return f"/api/tenants/{self.system.tenant.pk}/"

    @property
    def plants_url(self) -> str:
        return f"{self.tenant_url}regions/{self.system.region.pk}/plants/"

    @property
    def plant_url(self) -> str:
        return f"{self.plants_url}{self.plant.pk}/"

    def save(self, operation: str, revision: int = 1, **values: Any) -> Any:
        return self.client.post(
            f"{self.plant_url}capacity/",
            {"operation": operation, "revision": revision, **values},
            content_type="application/json",
        )


def make_capacity_site(
    monkeypatch: pytest.MonkeyPatch, periods: list[dict[str, Any]]
) -> CapacitySite:
    system, plant = neutral_plant(monkeypatch)
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
        dc_capacity_mw=130.48, export_limit_mw=100
    )
    plant.refresh_from_db()
    facts = record_facts(system, plant, periods)
    monkeypatch.setattr(timezone, "now", lambda: MORNING)
    client = Client()
    client.force_login(system.member)
    return CapacitySite(system, plant, facts, client)


@pytest.fixture
def capacity_site(monkeypatch: pytest.MonkeyPatch) -> CapacitySite:
    return make_capacity_site(monkeypatch, [FIRST, SECOND])
