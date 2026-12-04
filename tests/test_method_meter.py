from datetime import datetime, timedelta

import pytest
from django.utils import timezone

from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.metering.models import EpiasConnection
from pyracast.plants.models import PlantConfiguration, ProductionObservation
from tests.support.method_issues import SLOT, neutral_plant
from tests.support.provisional_measurements import DAY, acquisition

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(("quality", "minute"), [("curtailed", 0), ("invalid", 0), ("valid", 30)])
def test_a_newer_configuration_replaces_overlapping_meter_even_without_valid_hours(
    monkeypatch: pytest.MonkeyPatch, quality: str, minute: int
) -> None:
    from pyracast.plants.measurements import select_plant_meter

    system, plant = neutral_plant(monkeypatch)
    old = plant.current_configuration
    assert old is not None
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=2,
        settlement_plant_id=77,
        eic="EIC",
        name="Plant",
        connected_by=system.member,
    )
    acquisition((old, connection), values=["26"] * 4 + [None] * 20)
    newer = PlantConfiguration.objects.create(
        plant=plant,
        region=system.region,
        binding=system.binding,
        region_revision=system.binding.region_revision,
        latitude=system.binding.latitude,
        longitude=system.binding.longitude,
        timezone=system.binding.timezone,
        revision=old.revision + 1,
        dc_capacity_mw=100,
        export_limit_mw=76,
        created_by=system.member,
    )
    start, end = local_day_bounds(DAY, system.region.timezone)
    correction_start = start + timedelta(hours=1, minutes=minute)
    ProductionObservation.objects.create(
        plant=plant,
        configuration=newer,
        starts_at=correction_start,
        ends_at=correction_start + timedelta(hours=1),
        energy_mwh=5,
        quality=quality,
        source="meter correction",
        recorded_by=system.member,
    )

    rows, dropped = select_plant_meter(plant, start, end, SLOT)
    retained = (0, 3) if minute else (0, 2, 3)
    assert [(row.starts_at, row.energy_mwh) for row in rows] == [
        (start + timedelta(hours=index), 26) for index in retained
    ]
    assert dropped == (1 if minute else 0)


def test_meter_selection_uses_the_production_and_outages_known_at_the_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.measurements import select_plant_meter

    system, plant = neutral_plant(monkeypatch)
    assert plant.current_configuration_id is not None
    old = PlantConfiguration.objects.get(pk=plant.current_configuration_id)
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=2,
        settlement_plant_id=77,
        eic="EIC",
        name="Plant",
        connected_by=system.member,
    )
    start, end = local_day_bounds(DAY, system.region.timezone)

    def hour(index: int) -> datetime:
        return start + timedelta(hours=index)

    acquisition((old, connection), values=["26"] * 8 + [None] * 16)
    acquisition(
        (old, connection),
        minute=1,
        values=["99"] * 24,
        collected_at=SLOT + timedelta(minutes=1),
        available_at=SLOT + timedelta(minutes=2),
    )
    newer = PlantConfiguration.objects.create(
        plant=plant,
        region=system.region,
        binding=system.binding,
        region_revision=system.binding.region_revision,
        latitude=system.binding.latitude,
        longitude=system.binding.longitude,
        timezone=system.binding.timezone,
        revision=old.revision + 1,
        dc_capacity_mw=100,
        export_limit_mw=76,
        created_by=system.member,
    )

    def observation(index: int, energy: float, quality: str = "valid", minutes: int = 60) -> None:
        ProductionObservation.objects.create(
            plant=plant,
            configuration=newer,
            starts_at=hour(index),
            ends_at=hour(index) + timedelta(minutes=minutes),
            energy_mwh=energy,
            quality=quality,
            source="meter correction",
            recorded_by=system.member,
        )

    observation(0, 42)
    for index, quality in ((9, "curtailed"), (10, "invalid")):
        observation(index, 5, quality)
    observation(11, 3, minutes=30)
    for index, recorded in ((1, SLOT - timedelta(hours=1)), (2, SLOT + timedelta(hours=1))):
        monkeypatch.setattr(timezone, "now", lambda moment=recorded: moment)
        save_incident(
            system.member,
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            kind="grid",
            title="Grid stopped",
            notes="",
            starts_at=hour(index),
            ends_at=hour(index + 1),
            available_dc_mw=None,
            available_inverter_mw=None,
            available_export_mw=None,
        )
    observation(12, 70)

    rows, dropped = select_plant_meter(plant, start, end, SLOT)
    assert [(row.starts_at, row.energy_mwh) for row in rows] == [
        (hour(0), 42),
        *((hour(index), 26) for index in range(2, 8)),
    ]
    assert dropped == 1
    assert select_plant_meter(plant, start, end, start) == ([], 0)
    assert select_plant_meter(plant, start, end, start - timedelta(days=365)) == ([], 0)
