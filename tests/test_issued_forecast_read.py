from copy import deepcopy
from datetime import datetime, timedelta
from typing import Any

import pytest
from django.utils import timezone

from pyracast.plants.models import Plant
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("resolution", [30, 60])
def test_forecast_uses_the_published_issue_at_each_resolution(
    series_reads: SeriesReads, resolution: int
) -> None:
    series_reads.snapshot(1)
    issue = series_reads.issue(1)
    series_reads.publish(1)

    answer = series_reads.forecast(1, resolution)
    assert answer["issue"] == {
        "issued_at": "2026-11-09T12:00:00Z",
        "slot_at": "2026-11-09T12:00:00Z",
    }
    assert issue.payloads is not None
    payload = public_result(issue.payloads[str(resolution)])
    assert answer["result"] == payload
    assert answer["result"]["energy_mwh"] == 24 * 76
    assert len(answer["result"]["intervals"]) == 1440 // resolution
    assert not {"inputs", "diagnostics", "steps", "mode", "facts"} & keys(
        {key: value for key, value in answer.items() if key != "selection"}
    )
    assert answer["selection"] == {
        "mode": "auto",
        "rule": "latest",
        "forecast_id": issue.pk,
        "options": [
            {
                "forecast_id": issue.pk,
                "fetched_at": answer["issue"]["issued_at"],
                "slot_at": answer["issue"]["slot_at"],
            }
        ],
    }


def public_result(stored: dict[str, Any]) -> dict[str, Any]:
    expected = deepcopy(stored)
    for key in ("factor", "model_version", "provenance"):
        del expected[key]
    del expected["daylight"]["policy"]
    del expected["daylight"]["energy_scope"]
    expected["daylight"].setdefault("input_coverage_seconds", None)
    expected["daylight"].setdefault("input_coverage_fraction", None)
    for interval in expected["intervals"]:
        interval.setdefault("quality_flags", [])
    return expected


def keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value).union(*(keys(child) for child in value.values()))
    if isinstance(value, list):
        return set().union(*(keys(child) for child in value))
    return set()


@pytest.mark.parametrize("export", [50, 90, None])
def test_an_open_outage_updates_the_shown_issue(
    series_reads: SeriesReads, export: float | None
) -> None:
    series_reads.issue(1)
    series_reads.publish(1)
    series_reads.outage(export)

    outlook = series_reads.forecast(1)
    assert outlook.get("issue") is not None
    scenario = outlook["outage_scenario"]
    if export is None:
        assert scenario["status"] == "unknown_impact"
        assert scenario["result"]["energy_mwh"] is None
    else:
        assert scenario["status"] == "estimated"
        assert {row["mean_power_mw"] for row in scenario["result"]["intervals"]} == {
            min(export, 76)
        }


def test_an_open_outage_uses_the_issued_figures_without_private_metadata(
    series_reads: SeriesReads,
) -> None:
    issue = series_reads.issue(1)
    series_reads.publish(1)
    series_reads.outage(50)
    assert issue.payloads is not None
    for key in ("provenance", "factor", "model_version"):
        del issue.payloads["60"][key]
    stored_again(issue)

    forecast = series_reads.forecast(1)

    assert forecast["result"]["energy_mwh"] == 76 * 24
    assert forecast["outage_scenario"]["result"]["energy_mwh"] == 50 * 24


def test_an_issue_without_a_daylight_summary_keeps_its_full_day_figures(
    series_reads: SeriesReads,
) -> None:
    issue = series_reads.issue(-1)
    series_reads.publish(-1)
    assert issue.payloads is not None
    del issue.payloads["60"]["daylight"]
    stored_again(issue)

    result = series_reads.forecast(-1)["result"]

    assert result["energy_mwh"] == 76 * 24
    assert "daylight" not in result


def test_past_forecast_keeps_its_saved_scenario_and_today_uses_the_open_outage(
    series_reads: SeriesReads,
) -> None:
    issue = series_reads.issue(-1, frozen=True)
    series_reads.issue(0)
    series_reads.publish(-3)
    series_reads.outage()

    past = series_reads.forecast(-1)
    assert past.get("issue") is not None
    assert past["freshness"] == "archived"
    assert datetime.fromisoformat(past["as_of"]) == issue.cutoff_at
    assert "archived_forecast" in past["result"]["quality_flags"]
    assert issue.outage_scenarios is not None
    frozen = deepcopy(issue.outage_scenarios["60"])
    frozen["result"] = public_result(frozen["result"])
    assert past["outage_scenario"] == frozen
    today = series_reads.forecast(0)
    assert datetime.fromisoformat(today["issue"]["issued_at"]).date() == local_day(-1)
    assert today["outage_scenario"]["result"]["energy_mwh"] == 50 * 24


def test_issue_becomes_stale_strictly_after_one_day_and_fifteen_minutes(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    series_reads.issue(1, issued_at=NOW - timedelta(days=1, minutes=15))
    series_reads.publish(1)

    fresh = series_reads.forecast(1)
    assert fresh["freshness"] == "fresh"
    assert fresh["stale_reason"] is None
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(seconds=1))
    stale = series_reads.forecast(1)
    assert stale["freshness"] == "stale"
    assert stale["stale_reason"] == "collection_overdue"


@pytest.mark.parametrize("mode", ["auto", "best"])
def test_days_beyond_the_issue_horizon_are_refused(series_reads: SeriesReads, mode: str) -> None:
    series_reads.snapshot(3)
    series_reads.publish(1)
    response = series_reads.client.get(
        series_reads.path("forecast"), {"date": local_day(3).isoformat(), "selection_mode": mode}
    )
    assert response.status_code == 400
    assert response.json()["code"] == "date_out_of_range"


def test_an_issue_retains_the_configuration_it_was_published_with(
    series_reads: SeriesReads,
) -> None:
    issue = series_reads.issue(1)
    series_reads.publish(1)
    Plant.objects.filter(pk=series_reads.plant.pk).update(current_configuration=None)

    answer = series_reads.forecast(1)
    assert answer["configuration_id"] == issue.configuration_id
    assert "previous_configuration" in answer["result"]["quality_flags"]


@pytest.mark.parametrize(
    ("damage", "fault"),
    [
        ("steps", "TypeError"),
        ("step", "ValueError"),
        ("power", "OverflowError"),
        ("negative_power", "ValueError"),
        ("missing_power", "ValueError"),
        ("reversed_steps", "ValueError"),
        ("overlapping_steps", "ValueError"),
        ("utc_overflow", "OverflowError"),
        ("naive_step", "ValueError"),
        ("missing:limit_mw", "KeyError"),
        ("invalid:limit_mw", "TypeError"),
        ("zero_limit", "ValueError"),
        ("missing:configuration", "KeyError"),
        ("invalid:configuration", "TypeError"),
        ("frozen_scenario", "ValueError"),
    ],
)
def test_a_damaged_method_record_is_refused_without_exposing_its_body(
    series_reads: SeriesReads, damage: str, fault: str, caplog: pytest.LogCaptureFixture
) -> None:
    frozen = damage == "frozen_scenario"
    offset = -1 if frozen else 1
    resolution = "30" if damage == "invalid:configuration" else "60"
    issue = series_reads.issue(offset, frozen=frozen)
    series_reads.publish(-3 if frozen else offset)
    assert issue.payloads is not None
    assert issue.steps is not None
    result = issue.payloads[resolution]
    steps = issue.steps
    operation, _, field = damage.partition(":")
    match operation:
        case "steps":
            issue.steps = []
        case "step":
            steps[0]["end"] = steps[0]["start"]
        case "power":
            steps[0]["power_mw"] = 10**400
        case "negative_power":
            steps[0]["power_mw"] = -1
        case "missing_power":
            steps[0]["power_mw"] = None
        case "reversed_steps":
            steps[0], steps[1] = steps[1], steps[0]
        case "overlapping_steps":
            steps[0]["end"] = steps[1]["end"]
        case "utc_overflow":
            steps[0]["start"] = "0001-01-01T00:00:00+23:59"
        case "naive_step":
            steps[0]["start"] = (
                datetime.fromisoformat(steps[0]["start"]).replace(tzinfo=None).isoformat()
            )
        case "missing":
            del result[field]
        case "invalid":
            result[field] = []
        case "zero_limit":
            result["limit_mw"] = 0
        case "frozen_scenario":
            assert issue.outage_scenarios is not None
            issue.outage_scenarios[resolution]["status"] = "broken"
    if not frozen:
        series_reads.outage()
    stored_again(issue)

    series_reads.client.raise_request_exception = False
    response = series_reads.client.get(
        series_reads.path("forecast"),
        {"date": local_day(offset).isoformat(), "resolution_minutes": resolution},
    )
    assert response.status_code == 400
    assert response.json()["code"] == "calculation_out_of_range"
    assert [
        record.getMessage().split("record=")[-1]
        for record in caplog.records
        if "forecast_read_fault" in record.getMessage()
    ] == [
        f"method_issue:{issue.pk} error={fault}",
    ]
    if frozen:
        series_reads.meter(-2)
        series_reads.meter(-1)
        series_reads.issue(-2)
        comparison = series_reads.read(
            "performance",
            start_date=local_day(-2).isoformat(),
            end_date=local_day(-1).isoformat(),
        )
        neighbour, damaged = comparison["days"]
        assert comparison["matched_days"] == 1
        assert neighbour["status"] == "matched"
        assert damaged["reason"] == "invalid_forecast_data"
        assert damaged["predicted_energy_mwh"] is None
