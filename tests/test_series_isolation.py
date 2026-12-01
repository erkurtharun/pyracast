import json

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from tests.support.domain import NOW
from tests.support.performance_history import activated_calibration
from tests.support.series_reads import HOUR, MEMBERS, SeriesReads, days_by_date, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


def test_saved_times_and_issue_ids_are_refused_before_loading_issues(
    series_reads: SeriesReads,
) -> None:
    snapshot = series_reads.snapshot(1)
    issuance = series_reads.plant.forecastissuance_set.get(snapshot=snapshot)
    issue = series_reads.issue(1)
    series_reads.publish(1)
    for identifier in (snapshot.pk, issuance.pk, issue.pk):
        with CaptureQueriesContext(connection) as queries:
            response = series_reads.client.get(
                series_reads.path("forecast"),
                {"date": local_day(1).isoformat(), "forecast_id": str(identifier)},
            )
        assert response.status_code == 400
        assert "forecast_id" in response.json()["fields"]
        assert all('FROM "plants_methodissue"' not in query["sql"] for query in queries)


def test_active_calibration_does_not_change_an_issue_and_satellite_uses_its_own_answer(
    series_reads: SeriesReads,
) -> None:
    series_reads.seed_readings()
    series_reads.issue(-1)
    satellite = series_reads.forecast(-1, data_source="satellite")
    series_reads.publish(-1)
    forecast = series_reads.forecast(-1)
    assert forecast.get("issue") is not None
    assert forecast["calibration_id"] is None
    assert series_reads.forecast(-1, data_source="satellite") == satellite
    comparison = series_reads.compare(-1, -1)
    days = days_by_date(series_reads)

    configuration = series_reads.plant.current_configuration
    assert configuration is not None
    activated_calibration(series_reads.system, configuration, 0.5, local_day(-20), NOW - HOUR)
    assert series_reads.forecast(-1) == forecast
    assert series_reads.compare(-1, -1) == comparison
    assert days_by_date(series_reads)[local_day(-1).isoformat()] == days[local_day(-1).isoformat()]


def test_active_calibration_leaves_a_live_issue_and_its_outage_scenario_unchanged(
    series_reads: SeriesReads,
) -> None:
    series_reads.issue(1)
    series_reads.publish(1)
    series_reads.outage()
    forecast = series_reads.forecast(1)
    assert forecast["issue"] is not None
    assert forecast["outage_scenario"]["status"] == "estimated"
    assert forecast["calibration_id"] is None

    configuration = series_reads.plant.current_configuration
    assert configuration is not None
    activated_calibration(series_reads.system, configuration, 0.5, local_day(-20), NOW - HOUR)
    updated = series_reads.forecast(1)
    assert updated["result"] == forecast["result"]
    assert updated["outage_scenario"] == forecast["outage_scenario"]
    assert updated["calibration_id"] is None


def test_customer_answers_never_name_the_weather_models(series_reads: SeriesReads) -> None:
    series_reads.issue(-1, frozen=True)
    series_reads.issue(0)
    series_reads.issue(1)
    series_reads.publish(-3)
    series_reads.outage()
    series_reads.meter(-1)

    forecasts = [
        series_reads.forecast(offset, resolution)
        for offset in (-1, 0, 1)
        for resolution in (30, 60)
    ]
    days = series_reads.read("days")
    comparison = series_reads.compare(-1, -1)
    calibration = series_reads.read("calibration/automation")

    assert all(answer["issue"] is not None for answer in forecasts)
    assert all(answer["outage_scenario"] is not None for answer in forecasts)
    issued_days = {day["date"] for day in days["forecast"] if day["issue"] is not None}
    assert {local_day(offset).isoformat() for offset in (-1, 0, 1)} <= issued_days
    assert [day["issue"] is not None for day in comparison] == [True]
    body = json.dumps([forecasts, days, comparison, calibration])
    assert [name for name in MEMBERS if name in body] == []


def test_free_issue_never_fills_a_published_day(series_reads: SeriesReads) -> None:
    series_reads.snapshot(1)
    series_reads.issue(1, mode="free")
    series_reads.publish(1)

    forecast = series_reads.forecast(1)
    assert forecast["result"] is None
    assert forecast["issue"] is None
    day = days_by_date(series_reads)[local_day(1).isoformat()]
    assert day["rows"] == []
    assert day["collected_at"] is None
