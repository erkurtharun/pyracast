from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from pyracast.plants.performance import production_comparison
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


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
    best = series_reads.forecast(-4, selection_mode="best")
    assert issued["issue"] == best["issue"]
    assert issued["predicted_energy_mwh"] == best["result"]["daylight"]["energy_mwh"]
    assert missing["reason"] == "forecast_not_available"
    assert damaged["reason"] == partial["reason"] == "invalid_forecast_data"
    assert all(day["predicted_energy_mwh"] is None for day in (missing, damaged, partial))


@pytest.mark.parametrize("period", [10, 90])
def test_comparison_fetches_publications_and_issues_once_per_range(
    series_reads: SeriesReads, period: int
) -> None:
    series_reads.snapshot(-2)
    series_reads.issue(-1)
    series_reads.publish(-1)
    with CaptureQueriesContext(connection) as queries:
        production_comparison(
            series_reads.plant, start_date=local_day(-period), end_date=local_day(-1)
        )
    assert sum('FROM "plants_publishedseries"' in query["sql"] for query in queries) == 1
    assert sum('FROM "plants_methodissue"' in query["sql"] for query in queries) == 2
    assert len(queries) <= 8


@pytest.mark.parametrize("tied", [False, True], ids=["closest", "watt-hour-tie"])
def test_comparison_scores_the_best_offered_forecast(series_reads: SeriesReads, tied: bool) -> None:
    read = series_reads
    read.publish(-1)
    read.meter(-1, 8)
    zone = ZoneInfo("Europe/Istanbul")
    early_time = datetime.combine(local_day(-3), time(9, 50), zone)
    earlier_slot = datetime.combine(local_day(-2), time(8, 50), zone)
    new_slot = datetime.combine(local_day(-2), time(9, 50), zone)
    early = read.issue(-1, issued_at=early_time, power_mw=20 if not tied else 5)
    auto = read.issue(
        -1, slot_at=earlier_slot, issued_at=new_slot + timedelta(minutes=10), power_mw=21
    )
    newest = read.issue(-1, issued_at=new_slot, power_mw=21.000000001 if tied else 40)
    cutoff = datetime.combine(local_day(-1), time(6), zone)
    for instant in (cutoff, cutoff + timedelta(hours=1)):
        read.issue(-1, issued_at=instant, cutoff_at=cutoff, power_mw=20)

    expected = newest if tied else early
    compared = read.compare(-1, -1)[0]
    assert datetime.fromisoformat(compared["issue"]["slot_at"]) == expected.slot_at
    best = read.forecast(-1, selection_mode="best")
    assert compared["issue"] == best["issue"]
    assert compared["predicted_energy_mwh"] == best["result"]["daylight"]["energy_mwh"]
    automatic = read.forecast(-1)
    assert (
        datetime.fromisoformat(automatic["issue"]["slot_at"]) == (newest if tied else auto).slot_at
    )
