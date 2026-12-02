import logging
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from pyracast.irradiance import local_day_bounds
from pyracast.plants import performance
from pyracast.plants.models import MethodIssue, ProductionObservation
from pyracast.plants.performance import production_comparison
from pyracast.solar import daylight_window
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)

ZONE = ZoneInfo("Europe/Istanbul")


def _slot(offset: int, hour: int, minute: int = 50) -> datetime:
    return datetime.combine(local_day(offset), time(hour, minute), ZONE)


def _issue(
    read: SeriesReads, offset: int, slot: datetime, total: float, *, delay: int = 0
) -> MethodIssue:
    binding = read.system.binding
    start, end = local_day_bounds(local_day(offset), binding.timezone)
    daylight = daylight_window(
        local_day(offset), binding.timezone, binding.latitude, binding.longitude
    )
    hour = timedelta(hours=1)
    hours = sum(
        any(
            begin < start + (index + 1) * hour and start + index * hour < finish
            for begin, finish in daylight.windows
        )
        for index in range((end - start) // hour)
    )
    return read.issue(
        offset,
        slot_at=slot,
        issued_at=slot + timedelta(minutes=delay),
        power_mw=total / hours,
    )


def _meter_day(read: SeriesReads, offset: int, total: float) -> None:
    read.meter(offset, total / 24)


@pytest.fixture
def offered_issues(series_reads: SeriesReads) -> tuple[MethodIssue, MethodIssue, MethodIssue]:
    read = series_reads
    read.publish(-2)
    _meter_day(read, -2, 20)
    _meter_day(read, -1, 30)
    earlier = _issue(read, -2, _slot(-3, 8), 26, delay=7)
    latest = _issue(read, -2, _slot(-3, 9).astimezone(UTC), 22)
    _issue(read, -2, _slot(-4, 9), 20.5)
    tomorrow = _issue(read, -1, _slot(-2, 9), 33)
    return earlier, latest, tomorrow


def test_comparison_uses_the_series_of_each_past_day(series_reads: SeriesReads) -> None:
    for offset in range(-5, 0):
        series_reads.meter(offset)
        series_reads.snapshot(offset)
    series_reads.issue(-4)
    series_reads.issue(-2, damage=True)
    series_reads.issue(-1, partial=True)
    series_reads.publish(-4)

    solcast, issued, missing, damaged, partial = series_reads.compare(-5, -1)
    assert solcast["forecast_id"] is not None
    assert issued["forecast_id"] is issued["calibration_id"] is None
    assert solcast["issue"] is None
    automatic = series_reads.forecast(-4)
    assert issued["issue"] == automatic["issue"]
    assert issued["predicted_energy_mwh"] == automatic["result"]["daylight"]["energy_mwh"]
    assert missing["reason"] == "forecast_not_available"
    assert damaged["reason"] == partial["reason"] == "invalid_forecast_data"
    assert all(day["predicted_energy_mwh"] is None for day in (missing, damaged, partial))


@pytest.mark.parametrize("period", [10, 90])
@pytest.mark.parametrize("chosen", [None, "09:50"], ids=["automatic", "update-time"])
def test_comparison_fetches_publications_and_issues_once_per_range(
    series_reads: SeriesReads, period: int, chosen: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    series_reads.snapshot(-5)
    series_reads.publish(-4)
    for offset in range(-4, 0):
        _meter_day(series_reads, offset, 20)
        for clock in (time(8, 50), time(9, 50), time(9, 50, 30)):
            slot = datetime.combine(local_day(offset - 1), clock, ZONE)
            _issue(series_reads, offset, slot, 22, delay=7)
    comparison_queries = CaptureQueriesContext(connection)

    def measure(*args: Any, **kwargs: Any) -> dict[str, Any]:
        with comparison_queries:
            return production_comparison(*args, **kwargs)

    if chosen is None:
        with comparison_queries:
            result = production_comparison(
                series_reads.plant, start_date=local_day(-period), end_date=local_day(-1)
            )
        queries = comparison_queries
    else:
        monkeypatch.setattr(performance, "production_comparison", measure)
        with CaptureQueriesContext(connection) as queries:
            result = _comparison(series_reads, first=-period, forecast_time=chosen)
    assert sum('FROM "plants_publishedseries"' in query["sql"] for query in queries) == 1
    assert sum('FROM "plants_methodissue"' in query["sql"] for query in queries) == 2
    assert len(comparison_queries) <= 8
    assert result["matched_hours"] > 0


def _daylight_intervals(
    read: SeriesReads, offset: int, intervals: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    binding = read.system.binding
    windows = daylight_window(
        local_day(offset), binding.timezone, binding.latitude, binding.longitude
    ).windows
    return [
        row
        for row in intervals
        if any(
            begin < datetime.fromisoformat(row["end"])
            and finish > datetime.fromisoformat(row["start"])
            for begin, finish in windows
        )
    ]


@pytest.mark.parametrize("outage", [False, True], ids=["unadjusted", "with-outage"])
def test_comparison_returns_daylight_errors_for_the_scored_forecast(
    series_reads: SeriesReads, outage: bool
) -> None:
    read = series_reads
    read.publish(-1)
    power_mw = 40 if outage else 5
    if outage:
        read.outage(export_mw=35)
    read.issue(-1, power_mw=power_mw, frozen=outage)
    read.meter(-1, 4, by_hour={12: 0.0})
    forecast = read.forecast(-1)
    intervals = _daylight_intervals(read, -1, forecast["result"]["intervals"])
    if outage:
        scenario = _daylight_intervals(read, -1, forecast["outage_scenario"]["result"]["intervals"])
        assert [row["energy_mwh"] for row in scenario] == [35] * len(intervals)
    answer = _comparison(read, first=-1)
    [day] = answer["days"]
    assert day["status"] == "matched"
    rows = day["hours"]
    assert len(rows) == len(intervals)
    for row, interval in zip(rows, intervals, strict=True):
        start = datetime.fromisoformat(row["start"])
        assert start == datetime.fromisoformat(interval["start"])
        assert datetime.fromisoformat(row["end"]) == datetime.fromisoformat(interval["end"])
        assert row["predicted_energy_mwh"] == interval["energy_mwh"] == pytest.approx(power_mw)
        actual = 0 if start.astimezone(ZONE).hour == 12 else 4
        assert row["measured_energy_mwh"] == actual
        assert row["error_mwh"] == pytest.approx(power_mw - actual)
    assert answer["matched_hours"] == len(intervals)
    assert answer["hourly_mae_mwh"] == pytest.approx(power_mw - 4 + 4 / len(intervals))


def test_comparison_omits_hours_for_a_stored_forecast_without_an_interval_start(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.publish(-2)
    read.issue(-2, power_mw=5, missing_interval_start=True)
    read.issue(-1, power_mw=6)
    for offset in (-2, -1):
        read.meter(offset, 4)
    affected, intact = read.compare(-2, -1)
    assert affected["status"] == "missing"
    assert affected["reason"] == "invalid_forecast_data"
    assert intact["status"] == "matched"
    assert affected["hours"] == []
    expected = _daylight_intervals(read, -1, read.forecast(-1)["result"]["intervals"])
    assert [datetime.fromisoformat(row["start"]) for row in intact["hours"]] == [
        datetime.fromisoformat(row["start"]) for row in expected
    ]


def test_comparison_keeps_daily_scores_when_issued_hours_overlap(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture
) -> None:
    read = series_reads
    read.publish(-2)
    issue = read.issue(-2, power_mw=5, repeated_hour=12)
    read.issue(-1, power_mw=6)
    read.meter(-2, 4)
    read.meter(-1, 4)

    logger = "pyracast.forecasts.faults"
    with caplog.at_level(logging.WARNING, logger=logger):
        answer = _comparison(read)
    assert [
        (level, message)
        for name, level, message in caplog.record_tuples
        if name == logger and message.startswith("forecast_read_fault ")
    ] == [
        (
            logging.WARNING,
            f"forecast_read_fault plant {read.plant.pk} day={local_day(-2)} "
            "step=performance record=None error=ValueError",
        )
    ]
    affected, intact = answer["days"]
    assert answer["matched_days"] == 2
    assert affected["status"] == intact["status"] == "matched"
    assert issue.payloads is not None
    assert affected["predicted_energy_mwh"] == issue.payloads["60"]["daylight"]["energy_mwh"]
    assert affected["measured_energy_mwh"] > 0
    assert affected["error_mwh"] == pytest.approx(
        affected["predicted_energy_mwh"] - affected["measured_energy_mwh"]
    )
    assert affected["hours"] == []
    expected = _daylight_intervals(read, -1, read.forecast(-1)["result"]["intervals"])
    assert [datetime.fromisoformat(row["start"]) for row in intact["hours"]] == [
        datetime.fromisoformat(row["start"]) for row in expected
    ]
    assert answer["matched_hours"] == len(expected) > 0
    assert answer["hourly_mae_mwh"] == pytest.approx(2)


def test_comparison_weights_each_compared_hour_equally(series_reads: SeriesReads) -> None:
    read = series_reads
    read.publish(-2)
    read.issue(-2, power_mw=5, missing_hour_energy=12)
    read.issue(-1, power_mw=8)
    read.meter(-2, 4)
    read.meter(-1, 4, by_hour={12: 0})
    first_count = len(_daylight_intervals(read, -2, read.forecast(-2)["result"]["intervals"])) - 1
    last_count = len(_daylight_intervals(read, -1, read.forecast(-1)["result"]["intervals"]))

    answer = _comparison(read)
    assert answer["matched_days"] == 2
    assert first_count != last_count
    assert [
        sum(hour["error_mwh"] is not None for hour in day["hours"]) for day in answer["days"]
    ] == [first_count, last_count]
    last_error = 4 * (last_count - 1) + 8
    assert answer["matched_hours"] == first_count + last_count
    assert answer["hourly_mae_mwh"] == pytest.approx(
        (first_count + last_error) / (first_count + last_count)
    )
    assert answer["hourly_mae_mwh"] != pytest.approx((1 + last_error / last_count) / 2)


def test_comparison_uses_the_hours_of_each_selected_update(
    series_reads: SeriesReads, offered_issues: tuple[MethodIssue, MethodIssue, MethodIssue]
) -> None:
    earlier, latest, tomorrow = offered_issues
    for clock, issues in ((None, (latest, tomorrow)), ("08:50", (earlier, None))):
        answer = (
            _comparison(series_reads)
            if clock is None
            else _comparison(series_reads, forecast_time=clock)
        )
        for day, issue in zip(answer["days"], issues, strict=True):
            if issue is None:
                assert day["reason"] == "no_forecast_at_time"
                assert day["hours"] == []
                continue
            assert datetime.fromisoformat(day["issue"]["slot_at"]) == issue.slot_at
            assert issue.payloads is not None
            offset = (issue.target_date - local_day(0)).days
            expected = _daylight_intervals(series_reads, offset, issue.payloads["60"]["intervals"])
            assert [
                (datetime.fromisoformat(row["start"]), row["predicted_energy_mwh"])
                for row in day["hours"]
            ] == [(datetime.fromisoformat(row["start"]), row["energy_mwh"]) for row in expected]


def test_comparison_omits_hours_for_unmatched_days(series_reads: SeriesReads) -> None:
    read = series_reads
    read.publish(-2)
    read.meter(-2)
    read.issue(-2, damage=True)
    read.issue(-1)
    damaged, missing = read.compare(-2, -1)
    assert damaged["reason"] == "invalid_forecast_data"
    assert missing["reason"] == "incomplete_or_invalid_day"
    assert [day["hours"] for day in (damaged, missing)] == [[], []]


def test_satellite_comparison_omits_hours(series_reads: SeriesReads) -> None:
    read = series_reads
    read.seed_readings()
    answer = _comparison(read, data_source="satellite")
    assert answer["matched_days"] > 0
    assert all(day["hours"] == [] for day in answer["days"])
    assert answer["matched_hours"] == 0
    assert answer["hourly_mae_mwh"] is None


def test_automatic_comparison_scores_the_same_forecasts_as_the_forecast_read(
    series_reads: SeriesReads, offered_issues: tuple[MethodIssue, MethodIssue, MethodIssue]
) -> None:
    _, latest, tomorrow = offered_issues
    for compared, offset, issue, total, error in zip(
        series_reads.compare(-2, -1), (-2, -1), (latest, tomorrow), (22, 33), (2, 3), strict=True
    ):
        assert datetime.fromisoformat(compared["issue"]["slot_at"]) == issue.slot_at
        automatic = series_reads.forecast(offset)
        assert compared["issue"] == automatic["issue"]
        assert compared["predicted_energy_mwh"] == pytest.approx(total)
        assert compared["error_mwh"] == pytest.approx(error)
        assert compared["rule"] == "closest_to_production"


def test_comparison_breaks_equal_distances_by_the_newer_slot(series_reads: SeriesReads) -> None:
    read = series_reads
    read.publish(-1)
    _meter_day(read, -1, 20)
    _issue(read, -1, _slot(-2, 8), 22, delay=67)
    newest = _issue(read, -1, _slot(-2, 9), 22.000000001)
    [compared] = read.compare(-1, -1)
    assert datetime.fromisoformat(compared["issue"]["slot_at"]) == newest.slot_at
    assert compared["issue"] == read.forecast(-1)["issue"]


def test_automatic_comparison_scores_the_same_older_fallback_as_the_forecast_read(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.publish(-1)
    _meter_day(read, -1, 20)
    older = _issue(read, -1, _slot(-3, 9), 22)
    [compared] = read.compare(-1, -1)
    assert datetime.fromisoformat(compared["issue"]["slot_at"]) == older.slot_at
    assert compared["issue"] == read.forecast(-1)["issue"]
    assert compared["rule"] == "latest"


def test_a_day_without_production_does_not_count_in_comparison(series_reads: SeriesReads) -> None:
    read = series_reads
    read.publish(-1)
    _issue(read, -1, _slot(-2, 9), 22)
    answer = _comparison(read, first=-1)
    assert answer["matched_days"] == 0
    assert answer["days"][0]["reason"] == "incomplete_or_invalid_day"


def test_comparison_scores_the_forecast_without_the_outage(series_reads: SeriesReads) -> None:
    read = series_reads
    read.publish(-1)
    _meter_day(read, -1, 20)
    read.outage(export_mw=1)
    read.issue(-1, issued_at=_slot(-2, 9), frozen=True)
    [compared] = read.compare(-1, -1)
    automatic = read.forecast(-1)
    assert (
        automatic["outage_scenario"]["result"]["daylight"]["energy_mwh"]
        != (automatic["result"]["daylight"]["energy_mwh"])
    )
    assert compared["predicted_energy_mwh"] == automatic["result"]["daylight"]["energy_mwh"]


def _comparison(read: SeriesReads, first: int = -2, **query: str) -> dict[str, Any]:
    return read.read(
        "performance",
        start_date=local_day(first).isoformat(),
        end_date=local_day(-1).isoformat(),
        **query,
    )


def test_comparison_offers_only_day_before_update_times_in_the_plant_timezone(
    series_reads: SeriesReads, offered_issues: tuple[MethodIssue, MethodIssue, MethodIssue]
) -> None:
    read = series_reads
    _issue(read, -2, _slot(-4, 7), 20)
    cutoff = _slot(-2, 6, 0)
    for minute, clock in enumerate((10, 11)):
        read.issue(
            -2,
            slot_at=_slot(-3, clock),
            issued_at=cutoff + timedelta(minutes=minute),
            cutoff_at=cutoff,
        )
    read.retrospective(-2, time(12, 50))

    answer = _comparison(read)
    assert answer["forecast_times"] == ["09:50", "08:50"]
    assert answer["forecast_time"] is None


def test_comparison_does_not_offer_update_times_for_saved_forecasts(
    series_reads: SeriesReads,
) -> None:
    series_reads.snapshot(-1)
    answer = _comparison(series_reads)
    assert answer["forecast_times"] == []
    assert answer["forecast_time"] is None


def test_a_chosen_time_skips_saved_forecasts_without_reading_their_issuances(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.meter(-2)
    read.meter(-1)
    read.snapshot(-2)
    read.issue(-1, issued_at=_slot(-2, 9))
    read.publish(-1)

    with CaptureQueriesContext(connection) as queries:
        answer = _comparison(read, forecast_time="09:50")

    saved, method = answer["days"]
    assert answer["matched_days"] == 1
    assert saved["reason"] == "no_forecast_at_time"
    assert saved["predicted_energy_mwh"] is None
    assert method["status"] == "matched"
    assert not any("plants_forecastissuance" in query["sql"] for query in queries)


def test_comparison_at_one_time_keeps_the_pick_when_production_changes(
    series_reads: SeriesReads, offered_issues: tuple[MethodIssue, MethodIssue, MethodIssue]
) -> None:
    earlier, _, _ = offered_issues
    answer = _comparison(series_reads, forecast_time="08:50")
    assert answer["forecast_time"] == "08:50"
    assert answer["forecast_times"] == ["09:50", "08:50"]
    assert answer["matched_days"] == 1
    compared, missing = answer["days"]
    assert datetime.fromisoformat(compared["issue"]["slot_at"]) == earlier.slot_at
    assert compared["predicted_energy_mwh"] == pytest.approx(26)
    assert compared["error_mwh"] == pytest.approx(6)
    assert compared["rule"] is None
    assert missing["reason"] == "no_forecast_at_time"
    assert missing["rule"] is None

    ProductionObservation.objects.filter(plant=series_reads.plant).delete()
    _meter_day(series_reads, -2, 26)

    compared, missing = series_reads.compare(-2, -1, forecast_time="08:50")
    assert datetime.fromisoformat(compared["issue"]["slot_at"]) == earlier.slot_at
    assert compared["error_mwh"] == pytest.approx(0, abs=1e-8)
    assert missing["reason"] == "incomplete_or_invalid_day"


@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize(
    ("value", "source"),
    [
        ("07:00", "forecast"),
        ("8:50", "forecast"),
        ("08:50:00", "forecast"),
        ("25:00", "forecast"),
        ("08:50", "satellite"),
        ("", "forecast"),
        (["07:00", "08:50"], "forecast"),
    ],
)
def test_comparison_refuses_a_time_the_range_cannot_use(
    series_reads: SeriesReads,
    offered_issues: tuple[MethodIssue, MethodIssue, MethodIssue],
    language: str,
    value: str | list[str],
    source: str,
) -> None:
    response = series_reads.client.get(
        series_reads.path("performance"),
        {
            "start_date": local_day(-2).isoformat(),
            "end_date": local_day(-1).isoformat(),
            "data_source": source,
            "forecast_time": value,
        },
        HTTP_ACCEPT_LANGUAGE=language,
    )
    assert response.status_code == 400
    assert response.json()["fields"] == {
        "forecast_time": {
            "en": "Choose one of this range's forecast times.",
            "tr": "Bu tarih aral\u0131ğ\u0131n\u0131n tahmin saatlerinden birini seçin.",
        }[language]
    }
