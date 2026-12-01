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
    for table in ("plants_publishedseries", "plants_methodissue"):
        assert sum(f'FROM "{table}"' in query["sql"] for query in queries) == 1
    assert len(queries) <= 7
