from datetime import datetime, timedelta

import pytest

from pyracast.forecasts.models import (
    CollectionJob,
    ForecastSnapshot,
    HistoricalReferenceImport,
)
from pyracast.forecasts.schedule import configure_schedule, get_schedule
from pyracast.forecasts.scheduler import enqueue_due
from pyracast.plants.approval import ReviewDecision, decide_review
from pyracast.plants.update_times import update_times
from tests.support.domain import NOW, make_system

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize(
    "endpoint", ["historical_import", "scaled_forecasts", "scaled_estimated_actuals"]
)
def test_provider_snapshots_and_imports_do_not_count_as_forecast_updates(
    endpoint: str,
    native: bool,
) -> None:
    system = make_system(approved=True)
    if native:
        job = CollectionJob.objects.get(binding=system.binding)
        CollectionJob.objects.filter(pk=job.pk).update(status="succeeded")
        ForecastSnapshot.objects.create(
            job=job,
            binding=system.binding,
            raw_payload={},
            normalized_intervals=[],
            collected_at=NOW,
            source_kind="forecast",
        )
    reference = (
        HistoricalReferenceImport.objects.create(
            binding=system.binding,
            content_sha256="a" * 64,
            source_name="authorized-export.json",
            source_settings={},
            imported_by=system.admin,
            created_at=NOW,
            interval_count=1,
        )
        if endpoint == "historical_import"
        else None
    )
    imported = CollectionJob.objects.create(
        binding=system.binding,
        reference_import=reference,
        endpoint=endpoint,
        target_date=NOW.date(),
        scheduled_for=NOW + timedelta(hours=1),
        available_at=NOW + timedelta(hours=1),
        status="succeeded",
    )
    ForecastSnapshot.objects.create(
        job=imported,
        binding=system.binding,
        raw_payload={},
        normalized_intervals=[],
        collected_at=NOW + timedelta(hours=1),
        source_kind="estimated_actuals" if endpoint != "scaled_forecasts" else "forecast",
    )
    schedule = get_schedule(system.tenant.pk, system.region.pk, NOW)

    assert update_times(schedule, NOW).last_success_at is None
    assert ForecastSnapshot.objects.filter(binding=system.binding).count() == (2 if native else 1)


@pytest.mark.parametrize("stop", ["disable_schedule", "suspend_plant"])
def test_the_next_planned_time_is_the_next_saved_clock(
    stop: str,
) -> None:
    system = make_system(approved=True)
    configure_schedule(
        system.member,
        system.tenant.pk,
        system.region.pk,
        enabled=True,
        times=["15:00", "09:00"],
        now=NOW,
    )
    morning = (NOW + timedelta(days=1)).replace(hour=6)
    enqueue_due(morning)
    CollectionJob.objects.filter(status="pending").update(status="succeeded")

    def next_collection(now: datetime) -> datetime | None:
        schedule = get_schedule(system.tenant.pk, system.region.pk, now)
        return update_times(schedule, now).next_collection_at

    later = morning + timedelta(hours=1)
    assert next_collection(later) == morning + timedelta(hours=6)
    assert next_collection(morning + timedelta(hours=7)) == morning + timedelta(days=1)
    retry_at = later + timedelta(minutes=30)
    CollectionJob.objects.filter(endpoint="forecasts", scheduled_for=morning).update(
        status="retry", available_at=retry_at
    )
    assert next_collection(later) == morning + timedelta(hours=6)
    if stop == "disable_schedule":
        configure_schedule(
            system.member, system.tenant.pk, system.region.pk, enabled=False, times=[], now=later
        )
    else:
        decide_review(system.admin, system.region.pk, ReviewDecision.SUSPEND, reason="Paused.")
    assert next_collection(later) is None
