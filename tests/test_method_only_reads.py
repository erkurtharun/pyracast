from datetime import datetime, timedelta
from itertools import product
from typing import Any

import pytest

from pyracast.forecasts.models import CollectionJob
from pyracast.plants.models import CalibrationRun, ForecastSeries, Plant
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.performance_history import activated_calibration, estimated_actuals
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)

FORECAST_KEYS = {
    "plant_id",
    "date",
    "timezone",
    "as_of",
    "configuration_id",
    "freshness",
    "stale_reason",
    "unavailable_reason",
    "result",
    "outage_scenario",
    "issue",
    "selection",
}
RESULT_KEYS = {
    "start",
    "end",
    "resolution_minutes",
    "limit_mw",
    "energy_mwh",
    "partial_energy_mwh",
    "coverage_fraction",
    "complete",
    "quality_flags",
    "daylight",
    "intervals",
    "configuration",
}
DAYLIGHT_KEYS = {
    "status",
    "sunrise",
    "sunset",
    "windows",
    "duration_seconds",
    "coverage_seconds",
    "valid_coverage_seconds",
    "coverage_fraction",
    "input_coverage_seconds",
    "input_coverage_fraction",
    "complete",
    "energy_mwh",
    "partial_energy_mwh",
}
INTERVAL_KEYS = {
    "start",
    "end",
    "mean_power_mw",
    "energy_mwh",
    "partial_energy_mwh",
    "coverage_fraction",
    "complete",
    "quality_flags",
}
CONFIGURATION_KEYS = {
    "id",
    "revision",
    "dc_capacity_mw",
    "inverter_capacity_mw",
    "export_limit_mw",
    "measurement_basis",
}
SCENARIO_KEYS = {"evaluated_at", "status", "incident_revision_ids", "incidents", "result"}
PRIVATE_KEYS = {"provenance", "factor", "model_version", "version", "members", "series", "policy"}


def _comparison(read: SeriesReads, first: int, last: int) -> dict[str, Any]:
    return read.read(
        "performance", start_date=local_day(first).isoformat(), end_date=local_day(last).isoformat()
    )


def _forecast_answers(read: SeriesReads) -> dict[tuple[int, int], bytes]:
    answers = {}
    for offset, resolution in product(range(-3, 3), (30, 60)):
        response = read.client.get(
            read.path("forecast"),
            {"date": local_day(offset).isoformat(), "resolution_minutes": str(resolution)},
        )
        assert response.status_code == 200, response.content
        answers[offset, resolution] = response.content
    return answers


def _other_answers(read: SeriesReads) -> dict[str, bytes]:
    tenant = f"/api/tenants/{read.system.tenant.pk}"
    region = f"{tenant}/regions/{read.system.region.pk}"
    paths = {
        "days": read.path("days"),
        "performance": (
            f"{read.path('performance')}?start_date={local_day(-10)}&end_date={local_day(-1)}"
        ),
        "sites": f"{tenant}/sites/",
        "schedule": f"{region}/collection-schedule/",
        "reminders": f"{region}/reminders/",
    }
    answers = {}
    for name, path in paths.items():
        response = read.client.get(path)
        assert response.status_code == 200, response.content
        answers[name] = response.content
    return answers


def _seed_archives(read: SeriesReads) -> None:
    configuration = read.plant.current_configuration
    assert configuration is not None
    active = activated_calibration(
        read.system, configuration, 0.8, local_day(-30), NOW - timedelta(days=10)
    )
    CalibrationRun.objects.create(
        plant=read.plant,
        configuration=configuration,
        binding=read.system.binding,
        requested_by=read.system.member,
        window_start=local_day(-20),
        window_end=local_day(-14),
        cutoff_at=NOW,
        completed_at=NOW,
        status="ready",
        factor=0.9,
    )
    Plant.objects.filter(pk=read.plant.pk).update(
        automatic_calibration_enabled=True,
        automatic_calibration_enabled_by=active.requested_by,
        next_calibration_check_at=NOW + timedelta(days=1),
    )
    for offset in range(-3, 3):
        read.snapshot(offset)
    estimated_actuals(read.system, local_day(-2), 0.25, NOW - timedelta(days=1))
    CollectionJob.objects.create(
        binding=read.system.binding,
        scheduled_for=NOW + timedelta(hours=1),
        available_at=NOW + timedelta(hours=1),
        target_date=local_day(1),
    )


def test_forecasts_do_not_change_when_provider_archives_are_stored(
    series_reads: SeriesReads,
) -> None:
    series_reads.publish(-1)
    for offset in range(-1, 3):
        series_reads.issue(offset)
    for offset in range(-3, 0):
        series_reads.meter(offset)
    before = _forecast_answers(series_reads)
    other_before = _other_answers(series_reads)

    _seed_archives(series_reads)

    after = _forecast_answers(series_reads)
    other_after = _other_answers(series_reads)
    changed_forecasts = [key for key in before if before[key] != after[key]]
    assert changed_forecasts == [], {
        "other_reads": [name for name in other_before if other_before[name] != other_after[name]],
    }
    for name in ("days", "performance", "sites", "schedule", "reminders"):
        assert other_after[name] == other_before[name], name


def _legacy_forecast(read: SeriesReads) -> int:
    snapshot = read.snapshot(-1)
    issuance = read.plant.forecastissuance_set.get(snapshot=snapshot, target_date=local_day(-1))
    for result in issuance.payloads.values():
        result["daylight"]["energy_mwh"] = 123.456
        result["energy_mwh"] = 123.456
    stored_again(issuance)
    read.meter(-1)
    return snapshot.pk


@pytest.mark.parametrize("published", [False, True], ids=["no-series", "published-series"])
def test_a_saved_forecast_supplies_no_customer_figures(
    series_reads: SeriesReads, published: bool
) -> None:
    forecast_id = _legacy_forecast(series_reads)
    if published:
        series_reads.publish(-1)

    outlooks = [
        series_reads.forecast(-1, resolution, **choice)
        for resolution in (30, 60)
        for choice in ({}, {"selection_mode": "best"})
    ]
    selected = series_reads.client.get(
        series_reads.path("forecast"),
        {"date": local_day(-1).isoformat(), "forecast_id": str(forecast_id)},
    )
    days = series_reads.read("days")["forecast"]
    comparison = _comparison(series_reads, -1, -1)

    for outlook in outlooks:
        assert outlook["freshness"] == "missing"
        assert outlook["result"] is outlook["issue"] is outlook["selection"] is None
    assert selected.status_code == 400, selected.content
    assert selected.json()["fields"]["forecast_id"] == "Choose one of this day's forecast times."
    assert all(day["total_mwh"] is None and day["rows"] == [] for day in days)
    assert comparison["matched_days"] == 0
    assert comparison["days"][0]["reason"] == "forecast_not_available"
    assert "123.456" not in str((outlooks, selected.content, days, comparison))


@pytest.mark.parametrize("endpoint", ["forecast", "days", "performance"])
def test_a_day_has_figures_only_with_an_issue(series_reads: SeriesReads, endpoint: str) -> None:
    _legacy_forecast(series_reads)
    series_reads.publish(-3)
    series_reads.issue(-3)
    series_reads.meter(-3)
    series_reads.publish(-2, ForecastSeries.SOLCAST)
    if endpoint == "forecast":
        for offset in (-3, -2, -1):
            outlook = series_reads.forecast(offset)
            assert (outlook["result"] is None) == (outlook["issue"] is None), outlook["date"]
    else:
        days, figure = (
            (series_reads.read("days")["forecast"], "total_mwh")
            if endpoint == "days"
            else (_comparison(series_reads, -3, -1)["days"], "predicted_energy_mwh")
        )
        for day in days:
            if day[figure] is not None:
                assert day["issue"] is not None, day["date"]


def _assert_public_values(value: object) -> None:
    if isinstance(value, dict):
        assert PRIVATE_KEYS.isdisjoint(value)
        for child in value.values():
            _assert_public_values(child)
    elif isinstance(value, list):
        for child in value:
            _assert_public_values(child)
    elif isinstance(value, str):
        assert value not in ForecastSeries.values


def _assert_result_keys(result: dict[str, Any]) -> None:
    assert set(result) == RESULT_KEYS
    assert set(result["daylight"]) == DAYLIGHT_KEYS
    assert all(set(window) == {"start", "end"} for window in result["daylight"]["windows"])
    assert result["intervals"]
    assert all(set(row) == INTERVAL_KEYS for row in result["intervals"])
    assert set(result["configuration"]) == CONFIGURATION_KEYS


@pytest.mark.parametrize(("offset", "resolution"), list(product((-1, 0, 1), (30, 60))))
def test_forecast_projects_the_public_figure_and_outage(
    series_reads: SeriesReads, offset: int, resolution: int
) -> None:
    series_reads.publish(-1)
    issue = series_reads.issue(offset, frozen=offset == -1)
    if offset == 0:
        series_reads.outage(50)

    outlook = series_reads.forecast(offset, resolution)

    assert outlook["result"] is not None
    assert datetime.fromisoformat(outlook["issue"]["issued_at"]) == issue.issued_at
    assert set(outlook) == FORECAST_KEYS
    assert set(outlook["issue"]) == {"slot_at", "issued_at"}
    _assert_result_keys(outlook["result"])
    scenario = outlook["outage_scenario"]
    if offset == 1:
        assert scenario is None
    else:
        assert set(scenario) == SCENARIO_KEYS
        _assert_result_keys(scenario["result"])
        assert {row["mean_power_mw"] for row in scenario["result"]["intervals"]} == {
            35 if offset == -1 else 50
        }
    _assert_public_values(outlook)


@pytest.mark.parametrize(("offset", "status"), [(-367, 400), (-366, 200), (2, 200), (3, 400)])
def test_forecast_date_window(series_reads: SeriesReads, offset: int, status: int) -> None:
    response = series_reads.client.get(
        series_reads.path("forecast"), {"date": local_day(offset).isoformat()}
    )

    assert response.status_code == status, response.content
    if status == 400:
        assert response.json()["code"] == "date_out_of_range"


def test_days_read_has_seven_past_days_and_two_future_days(series_reads: SeriesReads) -> None:
    dates = [day["date"] for day in series_reads.read("days")["forecast"]]

    assert dates == [local_day(offset).isoformat() for offset in range(-7, 3)]
