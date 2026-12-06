from datetime import datetime, timedelta

import pytest
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.metering.models import EpiasConnection
from pyracast.plants.models import PlantConfiguration, ProductionObservation
from tests.support.domain import System, plant_today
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
        production_start=plant_today(),
        mounting_type="fixed",
        plant=plant,
        region=system.region,
        binding=system.binding,
        region_revision=system.binding.region_revision,
        latitude=system.binding.latitude,
        longitude=system.binding.longitude,
        timezone=system.binding.timezone,
        revision=old.revision + 1,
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
        production_start=plant_today(),
        mounting_type="fixed",
        plant=plant,
        region=system.region,
        binding=system.binding,
        region_revision=system.binding.region_revision,
        latitude=system.binding.latitude,
        longitude=system.binding.longitude,
        timezone=system.binding.timezone,
        revision=old.revision + 1,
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
            Member(system.member),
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
            available_export_mw=0,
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


@pytest.fixture
def meter_day(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[System, PlantConfiguration, datetime, datetime]:
    system, plant = neutral_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=2,
        settlement_plant_id=77,
        eic="EIC",
        name="Plant",
        connected_by=system.member,
    )
    acquisition((configuration, connection), values=["26"] * 8 + [None] * 16)
    start, end = local_day_bounds(DAY, system.region.timezone)
    return system, configuration, start, end


@pytest.fixture(
    params=[
        pytest.param(
            (
                (
                    (1, 2, None, None),
                    (3, 4, None, 0),
                    (4, 5, 0, None),
                    (5, 6, 65, None),
                    (6, 7, None, 50),
                ),
                (0, 1, 2, 7),
                (1, 3, 4, 5, 6),
            ),
            id="closed-outages",
        ),
        pytest.param(
            (((1, None, None, None),), tuple(range(8)), tuple(range(1, 8))), id="open-unknown"
        ),
        pytest.param((((1, None, None, 0),), (0,), tuple(range(1, 8))), id="open-stop"),
        pytest.param(
            (((1, 1.5, None, None), (1.5, 2, None, 0)), (0, 2, 3, 4, 5, 6, 7), (1,)),
            id="touching-in-one-hour",
        ),
    ],
)
def outage_meter(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    meter_day: tuple[System, PlantConfiguration, datetime, datetime],
) -> tuple[PlantConfiguration, datetime, datetime, tuple[int, ...], tuple[int, ...]]:
    records, training_hours, outage_hours = request.param
    system, configuration, start, end = meter_day
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(hours=1))
    for first, last, dc_mw, export_mw in records:
        save_incident(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            configuration.plant_id,
            kind="grid",
            title="Grid outage",
            notes="",
            starts_at=start + timedelta(hours=first),
            ends_at=None if last is None else start + timedelta(hours=last),
            available_dc_mw=dc_mw,
            available_inverter_mw=None,
            available_export_mw=export_mw,
        )
    return configuration, start, end, training_hours, outage_hours


def test_training_keeps_meter_under_outages_with_unknown_remaining_capacity(
    outage_meter: tuple[PlantConfiguration, datetime, datetime, tuple[int, ...], tuple[int, ...]],
) -> None:
    from pyracast.plants.measurements import select_plant_meter

    configuration, start, end, training_hours, _ = outage_meter
    rows, dropped = select_plant_meter(configuration.plant, start, end, SLOT)

    assert [(row.starts_at, row.energy_mwh) for row in rows] == [
        (start + timedelta(hours=index), 26) for index in training_hours
    ]
    assert dropped == 0


def test_measurement_readers_label_every_recorded_outage(
    outage_meter: tuple[PlantConfiguration, datetime, datetime, tuple[int, ...], tuple[int, ...]],
) -> None:
    from pyracast.plants.measurements import select_measurements, select_production_measurements

    configuration, start, end, _, outage_hours = outage_meter
    measured, _ = select_measurements(configuration, start, end, SLOT)
    production = select_production_measurements(
        configuration.plant, configuration, start, end, SLOT
    )
    expected = [
        (start + timedelta(hours=index), "outage" if index in outage_hours else "valid")
        for index in range(8)
    ]

    assert [(row.starts_at, row.quality) for row in measured] == expected
    assert [(row.starts_at, row.quality) for row in production.selection.effective] == expected


def test_editing_a_stop_to_unknown_before_the_slot_restores_its_training_hour(
    monkeypatch: pytest.MonkeyPatch,
    meter_day: tuple[System, PlantConfiguration, datetime, datetime],
) -> None:
    from pyracast.plants.measurements import (
        select_measurements,
        select_plant_meter,
        select_production_measurements,
    )

    system, configuration, start, end = meter_day
    plant = configuration.plant
    outage_start = start + timedelta(hours=1)
    outage_end = start + timedelta(hours=2)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(hours=2))
    incident = save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Grid outage",
        notes="",
        starts_at=outage_start,
        ends_at=outage_end,
        available_dc_mw=None,
        available_inverter_mw=None,
        available_export_mw=0,
    )
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(hours=1))
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=incident.pk,
        expected_revision=incident.revision,
        kind="grid",
        title="Grid outage",
        notes="",
        starts_at=outage_start,
        ends_at=outage_end,
        available_dc_mw=None,
        available_inverter_mw=None,
        available_export_mw=None,
    )

    rows, dropped = select_plant_meter(plant, start, end, SLOT)
    hours = [start + timedelta(hours=index) for index in range(8)]
    assert [(row.starts_at, row.energy_mwh) for row in rows] == [(hour, 26) for hour in hours]
    assert dropped == 0

    measured, _ = select_measurements(configuration, start, end, SLOT)
    production = select_production_measurements(plant, configuration, start, end, SLOT)
    expected = [(hour, "outage" if hour == outage_start else "valid") for hour in hours]
    assert [(row.starts_at, row.quality) for row in measured] == expected
    assert [(row.starts_at, row.quality) for row in production.selection.effective] == expected
