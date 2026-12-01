from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from django.utils import timezone

from pyracast.forecast_method.contract import PlantFacts, Site
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.metering.models import EpiasConnection
from pyracast.method_forecasts.inputs import WeatherSite, dated_facts, prepare
from pyracast.openmeteo.access import Mode
from pyracast.plants.models import MethodIssueStatus, ProductionObservation
from tests.support.method_issues import SLOT, enroll, neutral_plant
from tests.support.provisional_measurements import DAY, acquisition

pytestmark = pytest.mark.django_db(transaction=True)

RUN_SLOT = datetime(2026, 11, 2, SLOT.hour, SLOT.minute, tzinfo=UTC)
TARGET = RUN_SLOT.date() + timedelta(days=1)


@pytest.fixture
def weather_site(monkeypatch: pytest.MonkeyPatch) -> WeatherSite:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    site = PlantFacts(Site(39, 35, 1000), system.region.timezone, dated_facts(facts))
    return WeatherSite(site, facts, RUN_SLOT, Mode.PAID)


def test_live_inputs_use_both_days_without_retrospective_metadata(
    weather_site: WeatherSite,
) -> None:
    live = prepare(weather_site, RUN_SLOT, {})
    assert live.inputs.target_days == (TARGET, TARGET + timedelta(days=1))
    assert set(live.target_runs) == {day.isoformat() for day in live.inputs.target_days}
    assert not {"meter_known_by", "target_days"} & live.manifest.keys()


def test_explicit_live_defaults_preserve_prepared_inputs(weather_site: WeatherSite) -> None:
    live = prepare(weather_site, RUN_SLOT, {})
    assert prepare(weather_site, RUN_SLOT, {}, target_days=None, meter_known_by=None) == live


def test_preparation_selects_only_the_requested_target_and_preserves_history(
    weather_site: WeatherSite,
) -> None:
    from tests.support.retrospective import held_run

    held_run(RUN_SLOT.replace(hour=0, minute=0), fetched_at=RUN_SLOT)
    held_run(RUN_SLOT.replace(hour=0, minute=0) - timedelta(days=1), fetched_at=RUN_SLOT)
    live = prepare(weather_site, RUN_SLOT, {})
    one_day = prepare(weather_site, RUN_SLOT, {}, target_days=(TARGET,))
    assert one_day.inputs.target_days == (TARGET,)
    assert one_day.inputs.runs
    assert {run.day for run in one_day.inputs.runs} == {TARGET}
    assert one_day.inputs.history == live.inputs.history
    assert set(one_day.target_runs) == {TARGET.isoformat()}
    assert one_day.manifest["target_days"] == [TARGET.isoformat()]


def test_an_input_failure_emits_only_the_prepared_target(weather_site: WeatherSite) -> None:
    from pyracast.method_forecasts.issue import failure_rows

    live = prepare(weather_site, RUN_SLOT, {})
    day = TARGET.isoformat()
    one_day = replace(
        live,
        inputs=replace(live.inputs, target_days=(TARGET,)),
        target_runs={day: live.target_runs[day]},
        elevations={day: live.elevations[day]},
    )
    rows = failure_rows(weather_site, None, MethodIssueStatus.METHOD_ERROR, {}, prepared=one_day)
    assert [(row.target_date, row.status) for row in rows] == [(TARGET, "method_error")]


def test_retrospective_meter_uses_the_request_vintage_and_stops_before_the_slot_day(
    weather_site: WeatherSite, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = weather_site.facts.plant
    configuration = plant.current_configuration
    assert configuration is not None
    member = configuration.created_by
    provider = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=2,
        settlement_plant_id=77,
        eic="EIC",
        name="Plant",
        connected_by=member,
    )
    start, end = local_day_bounds(DAY, weather_site.plant.timezone)
    hour = timedelta(hours=1)
    known_by = RUN_SLOT + 4 * hour
    acquired = acquisition(
        (configuration, provider),
        values=["26"] * 3 + [None] * 21,
        collected_at=RUN_SLOT + hour,
        available_at=RUN_SLOT + hour,
    )
    acquisition(
        (configuration, provider),
        minute=1,
        values=["99"] * 24,
        collected_at=known_by + hour,
        available_at=known_by + hour,
    )
    monkeypatch.setattr(timezone, "now", lambda: RUN_SLOT + 2 * hour)
    save_incident(
        member,
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        kind="grid",
        title="Grid outage",
        notes="",
        starts_at=start + hour,
        ends_at=start + 2 * hour,
        available_dc_mw=None,
        available_inverter_mw=None,
        available_export_mw=None,
    )
    ProductionObservation.objects.create(
        plant=plant,
        configuration=configuration,
        starts_at=end,
        ends_at=end + hour,
        energy_mwh=42,
        quality="valid",
        source="meter correction",
        recorded_by=member,
    )

    result = prepare(weather_site, known_by, {}, meter_known_by=known_by)
    assert [(row.start, row.energy_mwh) for row in result.inputs.meter] == [
        (start, 26),
        (start + 2 * hour, 26),
    ]
    assert result.manifest["meter_snapshot_ids"] == [acquired.pk]
    assert result.manifest["meter_known_by"] == known_by.isoformat()
