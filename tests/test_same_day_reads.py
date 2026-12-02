from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.conf import LazySettings
from django.utils import timezone

from pyracast.forecasts.models import CollectionJob, CollectionSchedule
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.plants.issued_forecasts import issued_days
from pyracast.plants.models import MethodIssue
from tests.support.method_issues import (
    fake_version,
    pending_slot,
    recorded_access,
    weather_transport,
)
from tests.support.series_reads import SeriesReads, days_by_date
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)


def update_at(day: date, hour: int) -> datetime:
    return datetime.combine(day, time(hour, 50), ZoneInfo("Europe/Istanbul")).astimezone(UTC)


@pytest.mark.parametrize("fail_later", [False, True])
def test_today_uses_the_latest_successful_update_and_past_days_use_pre_cutoff_values(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    fail_later: bool,
) -> None:
    read = series_reads
    day = read.facts.recorded_at.date() + 10 * DAY
    early, late = update_at(day, 8), update_at(day, 9)
    approved_at = early - 3 * DAY
    CollectionJob.objects.filter(binding=read.system.binding, endpoint="forecasts").update(
        scheduled_for=approved_at, available_at=approved_at, target_date=approved_at.date() + DAY
    )
    CollectionSchedule.objects.create(
        region=read.system.region, times=["08:50", "09:50"], effective_from=approved_at
    )
    read.publish(0, at=early - 2 * DAY)
    prior_early = read.issue(0, issued_at=early - DAY)
    prior_late = read.issue(0, issued_at=late - DAY)
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch)
    calls = fake_version(monkeypatch)

    def fail_same_day() -> None:
        if calls[-1].target_days == (day,):
            raise ArithmeticError("Calculation failed")

    for slot in (early, late):
        if slot == late and fail_later:
            calls = fake_version(monkeypatch, before_return=fail_same_day)
        monkeypatch.setattr(timezone, "now", lambda slot=slot: slot)
        deliver_method_issue(pending_slot(read.plant, slot).pk)
        shown = read.forecast(0)
        assert shown["selection"]["forecast_id"] not in (prior_early.pk, prior_late.pk)
        same_day = list(
            MethodIssue.objects.filter(
                plant=read.plant, target_date=day, slot_at__gte=early, status="issued"
            ).order_by("-slot_at")
        )
        assert [row.slot_at for row in same_day] == (
            [late, early] if slot == late and not fail_later else [early]
        )
        assert shown["selection"]["rule"] == "latest"
        assert [option["forecast_id"] for option in shown["selection"]["options"]] == [
            row.pk for row in (*same_day, prior_late, prior_early)
        ]
        assert shown["selection"]["forecast_id"] == same_day[0].pk
        assert days_by_date(read)[day.isoformat()]["issue"] == shown["issue"]
        assert issued_days(read.plant.pk, day, day, known_by=slot)[day].issue == same_day[0]

    read.meter(0)
    _, midnight = local_day_bounds(day, read.system.region.timezone)
    monkeypatch.setattr(timezone, "now", lambda: midnight + timedelta(minutes=1))
    past = read.forecast(0)
    assert past["selection"]["forecast_id"] == prior_late.pk
    assert [option["forecast_id"] for option in past["selection"]["options"]] == [
        prior_late.pk,
        prior_early.pk,
    ]
    offline_day = days_by_date(read)[day.isoformat()]
    assert offline_day["freshness"] == "archived"
    assert offline_day["issue"] == past["issue"]
    comparison = read.compare(0, 0)[0]["issue"]
    assert comparison == read.forecast(0, selection_mode="best")["issue"] == past["issue"]
    for issue in (prior_late, prior_early):
        manual = read.forecast(0, forecast_id=issue.pk)
        assert manual["selection"]["forecast_id"] == issue.pk
    for issue in same_day:
        response = read.client.get(
            read.path("forecast"), {"date": day.isoformat(), "forecast_id": str(issue.pk)}
        )
        assert response.status_code == 400
        assert set(response.json()["fields"]) == {"forecast_id"}
