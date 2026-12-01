from datetime import timedelta

import pytest
from pytest_django.fixtures import DjangoAssertNumQueries

from pyracast.plants.issue_choice import chosen_days
from pyracast.plants.issued_forecasts import published_series_by_day
from pyracast.plants.models import ForecastSeries
from pyracast.plants.published_series import published_series
from tests.support.domain import NOW
from tests.support.series_reads import SeriesReads, answers, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)

SCOPE = "forecasts_and_satellite_data"


def test_publication_starts_on_its_first_day_and_rollback_restores_the_prior_reads(
    series_reads: SeriesReads,
) -> None:
    series_reads.seed_readings()
    series_reads.issue(2)
    before = answers(series_reads)

    series_reads.publish(2)
    switched = answers(series_reads)
    assert switched["forecast"]["2/60/auto"].get("issue") is not None
    for name, forecast in before["forecast"].items():
        if not name.startswith("2/"):
            assert switched["forecast"][name] == forecast
    today, tomorrow = (local_day(offset).isoformat() for offset in (0, 1))
    assert [day for day in switched["days"]["forecast"] if day["date"] in (today, tomorrow)] == [
        day for day in before["days"]["forecast"] if day["date"] in (today, tomorrow)
    ]
    assert switched["comparison"] == before["comparison"]
    assert switched["calibration"] == before["calibration"]

    series_reads.publish(0, ForecastSeries.SOLCAST, at=NOW + timedelta(seconds=1))
    assert answers(series_reads) == before


def test_calibration_scope_changes_when_the_local_day_uses_the_published_method(
    series_reads: SeriesReads,
) -> None:
    assert series_reads.read("calibration/automation").get("calibration_scope") == SCOPE
    series_reads.publish(1)
    assert series_reads.read("calibration/automation")["calibration_scope"] == SCOPE
    series_reads.publish(0)
    assert series_reads.read("calibration/automation")["calibration_scope"] == "satellite_data"


def test_range_matches_single_day_publication_for_overlapping_edits(
    series_reads: SeriesReads, django_assert_num_queries: DjangoAssertNumQueries
) -> None:
    changes = [
        (-4, ForecastSeries.OPEN_BLEND_V2, NOW),
        (-2, ForecastSeries.SOLCAST, NOW + timedelta(minutes=1)),
        (2, ForecastSeries.OPEN_BLEND_V2, NOW + timedelta(minutes=2)),
        (4, ForecastSeries.SOLCAST, NOW + timedelta(minutes=2)),
        (10, ForecastSeries.SOLCAST, NOW + timedelta(minutes=3)),
        (8, ForecastSeries.OPEN_BLEND_V2, NOW + timedelta(minutes=4)),
    ]
    for first_offset, series, recorded_at in changes:
        series_reads.publish(first_offset, series, at=recorded_at)
    plant_id = series_reads.plant.pk
    first, last = local_day(-7), local_day(14)
    with django_assert_num_queries(1):
        selected = published_series_by_day(plant_id, first, last)
    assert selected == {
        local_day(offset): published_series(plant_id, local_day(offset)) for offset in range(-7, 15)
    }


def test_issue_selection_for_twenty_two_days_uses_three_queries(
    series_reads: SeriesReads, django_assert_num_queries: DjangoAssertNumQueries
) -> None:
    older = series_reads.issue(1)
    series_reads.issue(1, issued_at=NOW + timedelta(seconds=1))
    series_reads.issue(2, mode="free")
    series_reads.publish(1)
    with django_assert_num_queries(3):
        selections = chosen_days(
            series_reads.plant, local_day(-7), local_day(14), now=NOW, production=lambda _: None
        )
    assert selections[local_day(1)].issue == older
    assert selections[local_day(2)].issue is None
    assert local_day(0) not in selections
