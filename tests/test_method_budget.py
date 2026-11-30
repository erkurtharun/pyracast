import tracemalloc
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
from importlib.util import find_spec
from time import perf_counter

import pytest
from django.conf import LazySettings
from django.utils import timezone

from pyracast.hosted_weather.models import HostedRun
from tests.support.method_issues import (
    HISTORY_FROM,
    SLOT,
    enroll,
    fake_version,
    neutral_plant,
    pending_slot,
    recorded_access,
    weather_transport,
)

pytestmark = pytest.mark.django_db(transaction=True)


def test_a_full_weather_history_fits_the_slot_compute_budget(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    record_property: Callable[[str, object], None],
) -> None:
    from pyracast.method_forecasts.runtime import deliver_method_issue

    from pyracast.forecast_method.contract import Member
    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch)
    if find_spec("pyracast.forecast_method.method") is None:
        fake_version(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)
    for member in Member:
        runs: list[HostedRun] = []
        for offset in range(395):
            day = HISTORY_FROM + timedelta(days=offset)
            midnight = datetime.combine(day, time.min, UTC)
            cycles = (0, 18) if member in (Member.AIFS025, Member.IFS025) else (0,)
            for cycle in cycles:
                start = midnight + timedelta(hours=cycle)
                runs.append(
                    HostedRun(
                        model=member.value,
                        kind="single_run",
                        first_hour=start,
                        run_time=start,
                        hour_count=72,
                        latitude=39,
                        longitude=35,
                        mode="paid",
                        cell_latitude=39,
                        cell_longitude=35,
                        elevation_m=1000,
                        ghi=[400.0] * 72,
                        dni=[500.0] * 72,
                        dhi=[100.0] * 72,
                        temperature_2m=[15.0] * 72,
                        wind_speed_10m=[2.0] * 72,
                        request={},
                        fetched_at=SLOT - timedelta(hours=1),
                        sha256="0" * 64,
                    )
                )
        HostedRun.objects.bulk_create(runs, batch_size=150)

    tracemalloc.start()
    started = perf_counter()
    try:
        deliver_method_issue(job.pk)
        seconds = perf_counter() - started
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    record_property("compute_seconds", seconds)
    record_property("tracemalloc_peak_bytes", peak)
    assert seconds < 90
    assert peak < 350_000_000
    assert MethodIssue.objects.filter(plant=plant).count() == 2
