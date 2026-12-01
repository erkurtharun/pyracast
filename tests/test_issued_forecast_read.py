from datetime import datetime, timedelta
from typing import Any

import pytest
from django.utils import timezone

from pyracast.plants.models import Plant
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.series_reads import HOUR, MEMBERS, METHOD, SeriesReads, local_day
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
    assert answer["selection"] is None
    assert answer["issue"] == {
        "version": METHOD.value,
        "issued_at": "2026-11-09T12:00:00Z",
        "slot_at": "2026-11-09T12:00:00Z",
        "members": MEMBERS,
    }
    assert answer["snapshot_id"] is answer["issuance_id"] is answer["calibration_id"] is None
    assert answer["regional_irradiance"] is answer["production_diagnostic"] is None
    assert issue.payloads is not None
    payload = issue.payloads[str(resolution)]
    assert answer["result"] == payload
    assert answer["result"]["energy_mwh"] == 24 * 76
    assert len(answer["result"]["intervals"]) == 1440 // resolution
    assert set(answer["result"]["provenance"]) == {"series", "slot_at", "issued_at", "members"}
    assert not {"inputs", "diagnostics", "steps", "mode", "facts"} & keys(answer)


def keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value).union(*(keys(child) for child in value.values()))
    if isinstance(value, list):
        return set().union(*(keys(child) for child in value))
    return set()


@pytest.mark.parametrize("export", [50, None])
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
        assert all(row["mean_power_mw"] == export for row in scenario["result"]["intervals"])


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
    assert past["outage_scenario"] == issue.outage_scenarios["60"]
    today = series_reads.forecast(0)
    assert datetime.fromisoformat(today["issue"]["issued_at"]).date() == local_day(-1)
    assert today["outage_scenario"]["result"]["energy_mwh"] == 50 * 24


def test_issue_becomes_stale_strictly_after_twenty_four_hours(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    series_reads.issue(1, issued_at=NOW - 24 * HOUR)
    series_reads.publish(1)

    fresh = series_reads.forecast(1)
    assert fresh["freshness"] == "fresh"
    assert fresh["stale_reason"] is None
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(seconds=1))
    stale = series_reads.forecast(1)
    assert stale["freshness"] == "stale"
    assert stale["stale_reason"] == "collection_overdue"


def test_days_beyond_the_issue_horizon_show_no_forecast(series_reads: SeriesReads) -> None:
    series_reads.snapshot(3)
    series_reads.publish(1)
    day = series_reads.forecast(3)
    assert day["freshness"] == "missing"
    assert day["result"] is day["issue"] is None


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
        ("members", "TypeError"),
        ("member", "TypeError"),
        ("steps", "TypeError"),
        ("step", "ValueError"),
        ("power", "OverflowError"),
    ],
)
def test_a_damaged_method_record_is_refused_without_exposing_its_body(
    series_reads: SeriesReads, damage: str, fault: str, caplog: pytest.LogCaptureFixture
) -> None:
    issue = series_reads.issue(1)
    series_reads.publish(1)
    if damage in {"members", "member"}:
        assert issue.payloads is not None
        issue.payloads["60"]["provenance"]["members"] = "bad" if damage == "members" else [False]
    elif damage == "steps":
        issue.steps = []
    elif damage == "step":
        assert issue.steps is not None
        issue.steps[0]["end"] = issue.steps[0]["start"]
    else:
        assert issue.steps is not None
        issue.steps[0]["power_mw"] = 10**400
        series_reads.outage()
    stored_again(issue)

    response = series_reads.client.get(
        series_reads.path("forecast"),
        {"date": local_day(1).isoformat(), "resolution_minutes": "60"},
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
