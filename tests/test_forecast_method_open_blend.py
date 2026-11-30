import hashlib
import json
from dataclasses import replace
from datetime import date, datetime

import numpy as np
import pytest

from pyracast.forecast_method.contract import ChainMatrices, DayForecast, Member, MethodInput
from pyracast.forecast_method.open_blend import World, build_world, issue_day
from tests.support.open_blend import (
    FIXTURES,
    ExpectedDay,
    ParityFixture,
    case_chains,
    case_inputs,
    read_parity,
)


@pytest.fixture(scope="module")
def parity() -> ParityFixture:
    return read_parity()


def prepared(
    fixture: ParityFixture, name: str
) -> tuple[MethodInput, World, dict[Member, ChainMatrices], list[ExpectedDay]]:
    case = next(case for case in fixture["cases"] if case["name"] == name)
    inputs = case_inputs(fixture, case)
    daylight, elevation, chains = case_chains(inputs)
    return inputs, build_world(inputs, daylight, elevation), chains, case["expected"]


def assert_expected(actual: DayForecast, expected: ExpectedDay) -> None:
    assert actual.day == date.fromisoformat(expected["day"])
    assert actual.status == expected["status"]
    assert actual.members_used == tuple(expected["members_used"])
    diagnostics = actual.diagnostics
    assert dict(diagnostics.levels) == pytest.approx(expected["levels"], rel=1e-9)
    if expected["blend_mwh"] is None:
        assert diagnostics.blend_mwh is None
    else:
        assert diagnostics.blend_mwh == pytest.approx(expected["blend_mwh"], abs=1e-6)
    assert diagnostics.analog_history_hours == expected["analog_history_hours"]
    assert diagnostics.meter_days == expected["meter_days"]
    assert len(actual.hours) == len(expected["hours"])
    for hour, entry in zip(actual.hours, expected["hours"], strict=True):
        assert hour.start == datetime.fromisoformat(entry["start"])
        assert hour.source == entry["source"]
        if entry["power_mw"] is None:
            assert hour.power_mw is None
        else:
            assert hour.power_mw == pytest.approx(entry["power_mw"], abs=1e-6)


@pytest.mark.parametrize(
    "name",
    ["full", "icon_missing", "lone_member", "partial_slot_day", "short_analog", "short_meter"],
)
def test_day_forecast_matches_the_synthetic_reference(parity: ParityFixture, name: str) -> None:
    inputs, world, chains, expected = prepared(parity, name)

    for day, expected_day in zip(inputs.target_days, expected, strict=True):
        actual = issue_day(world, chains, day)
        assert_expected(actual, expected_day)
        assert dict(actual.diagnostics.runs) == {
            run.member: run.initialised_at
            for run in inputs.runs
            if run.day == day and run.member in actual.members_used
        }


def test_meter_after_the_cutoff_cannot_change_a_day_or_its_daylight_coverage(
    parity: ParityFixture,
) -> None:
    inputs, world, chains, _ = prepared(parity, "full")
    day = inputs.target_days[0]
    day_index = world.days.index(day)
    late_meter = np.where(world.day_index >= day_index - 1, 50.0, world.meter_mwh)

    expected = issue_day(world, chains, day)
    actual = issue_day(replace(world, meter_mwh=late_meter), chains, day)

    assert actual == expected
    daylight = world.daylight[world.day_index == day_index]
    assert daylight.any()
    assert all(
        hour.power_mw is not None
        for hour, sun_up in zip(actual.hours, daylight, strict=True)
        if sun_up
    )


def test_partial_slot_day_does_not_change_tomorrow(parity: ParityFixture) -> None:
    inputs, world, chains, _ = prepared(parity, "full")
    _, partial, partial_chains, _ = prepared(parity, "partial_slot_day")
    tomorrow = inputs.target_days[0]

    assert issue_day(world, chains, tomorrow) == issue_day(partial, partial_chains, tomorrow)


def test_one_member_cannot_issue_hours(parity: ParityFixture) -> None:
    inputs, world, chains, _ = prepared(parity, "lone_member")

    actual = issue_day(world, chains, inputs.target_days[-1])

    assert actual.status == "too_few_members"
    assert actual.hours == ()


def test_identical_inputs_give_identical_forecasts(parity: ParityFixture) -> None:
    inputs, world, chains, _ = prepared(parity, "full")
    day = inputs.target_days[-1]

    first = issue_day(world, chains, day)
    second = issue_day(world, chains, day)

    assert first == second


def test_missing_weather_at_the_end_of_the_second_target_night_still_gives_a_complete_day(
    parity: ParityFixture,
) -> None:
    inputs, world, chains, _ = prepared(parity, "full")
    day = inputs.target_days[-1]
    tail = np.flatnonzero(world.day_index == world.days.index(day))[-3:]
    assert not world.daylight[tail].any()
    for chain in chains.values():
        chain.power_mw[tail] = np.nan
        chain.clear_mw[tail] = np.nan

    actual = issue_day(world, chains, day)

    assert actual.status == "issued"
    assert [(hour.power_mw, hour.source) for hour in actual.hours[-3:]] == [(0, "blend")] * 3


def test_missing_daylight_returns_all_hours_with_the_gap_marked(parity: ParityFixture) -> None:
    inputs, world, chains, _ = prepared(parity, "full")
    day = inputs.target_days[-1]
    rows = np.flatnonzero(world.day_index == world.days.index(day))
    hour_index = int(np.flatnonzero(world.daylight[rows])[4])
    for chain in chains.values():
        chain.power_mw[rows[hour_index]] = np.nan
        chain.clear_mw[rows[hour_index]] = np.nan

    actual = issue_day(world, chains, day)

    assert actual.status == "missing_hours"
    assert len(actual.hours) == len(rows)
    assert actual.hours[hour_index].source == "missing"
    assert actual.hours[hour_index].power_mw is None


def test_synthetic_fixtures_match_their_manifest_and_size_limit() -> None:
    manifest_path = FIXTURES / "open_blend_parity.manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert set(manifest["files"]) == {"open_blend_parity.json", "open_blend_chain.npz"}
    total = manifest_path.stat().st_size
    for filename, metadata in manifest["files"].items():
        contents = (FIXTURES / filename).read_bytes()
        assert hashlib.sha256(contents).hexdigest() == metadata["sha256"]
        assert len(contents) == metadata["bytes"]
        total += len(contents)
    assert total <= 1_500_000
