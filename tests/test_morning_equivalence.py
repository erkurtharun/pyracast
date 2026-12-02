from dataclasses import replace

import pytest

from pyracast.forecast_method.contract import Member
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.inputs import WeatherSite, prepare
from pyracast.method_forecasts.issue import compute_rows
from pyracast.method_forecasts.runtime import plant_facts
from pyracast.openmeteo.access import Mode
from tests.support.morning import (
    AFTER,
    REFERENCE,
    TOMORROW,
    WINDOW,
    Morning,
    forecast_payloads,
    hold_run,
    morning_version,
)
from tests.support.morning import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)


def test_the_same_held_inputs_make_the_same_forecasts_at_either_time(morning: Morning) -> None:
    morning.hold_previous()
    for member in Member:
        hold_run(member, gate_run(member, REFERENCE), REFERENCE)
    morning_version(morning)
    configuration = morning.plant.current_configuration
    assert configuration is not None
    site = WeatherSite(
        plant_facts(morning.system.region, morning.facts), morning.facts, REFERENCE, Mode.PAID
    )
    saved = prepare(site, REFERENCE, {})
    old_site = replace(site, slot=WINDOW[2])
    previous = prepare(old_site, REFERENCE, {})
    assert saved.target_runs == previous.target_runs
    assert saved.target_runs[TOMORROW.isoformat()]
    assert saved.inputs.target_days == (TOMORROW, AFTER)
    for digest in ("history_sha256", "meter_sha256"):
        assert saved.manifest[digest] == previous.manifest[digest]

    rows = compute_rows(site, configuration, saved, lambda: 0)
    old = compute_rows(old_site, configuration, previous, lambda: 0)
    alone = prepare(site, REFERENCE, {}, target_days=(TOMORROW,))
    single = compute_rows(site, configuration, alone, lambda: 0)
    assert all(row.status == "issued" and row.payloads is not None for row in rows)
    assert [forecast_payloads(row) for row in rows] == [forecast_payloads(row) for row in old]
    assert forecast_payloads(rows[0]) == forecast_payloads(single[0])
    assert saved.target_runs[TOMORROW.isoformat()] == alone.target_runs[TOMORROW.isoformat()]
