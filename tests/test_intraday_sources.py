from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from pyracast.forecasts.faults import DamagedStoredDataError
from pyracast.forecasts.intraday import completed_actual_intervals, native_actual_snapshots
from pyracast.irradiance import local_day_bounds
from pyracast.plants.forecast_sources import replay_composition
from tests.support.invariants import stored_again
from tests.support.performance_history import estimated_actuals
from tests.support.plant_operations import make_plant, publish_snapshot, snapshot_for

pytestmark = pytest.mark.django_db(transaction=True)
DAY = date(2026, 11, 9)


@pytest.mark.parametrize("ineligible", ["collected", "available", "issued", "failed", "endpoint"])
def test_native_actuals_respect_knowledge_and_source_boundaries(
    monkeypatch: pytest.MonkeyPatch, ineligible: str
) -> None:
    system, _ = make_plant(monkeypatch)
    start, end = local_day_bounds(DAY, system.binding.timezone)
    at = start + timedelta(hours=12)
    actual = estimated_actuals(system, DAY, 0.4, at - timedelta(minutes=1))
    if ineligible in {"collected", "available", "issued"}:
        setattr(actual, f"{ineligible}_at", at + timedelta(seconds=1))
        stored_again(actual)
    else:
        if ineligible == "failed":
            actual.job.status = "failed"
        else:
            actual.job.endpoint = "forecasts"
        actual.job.save()
    assert native_actual_snapshots(system.binding, start, end, at) == []


def test_interval_clipping_requires_the_native_actual_to_have_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    at = start + timedelta(minutes=30)
    actual = estimated_actuals(system, DAY, 0.4, at)
    row = {**actual.normalized_intervals[0], "source_snapshot_id": actual.pk}
    row["original_end"] = (at + timedelta(minutes=30)).isoformat()
    assert completed_actual_intervals([row], at) == ()
    assert completed_actual_intervals([row], datetime.fromisoformat(row["original_end"])) == (row,)


@pytest.mark.parametrize("power", [None, True, -1, float("inf"), 0.0])
def test_completed_actuals_keep_finite_nonnegative_numeric_power(power: object) -> None:
    start = datetime(2026, 11, 9, tzinfo=UTC)
    end = start + timedelta(minutes=30)
    row = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "source_snapshot_id": 7,
        "power_kw": power,
    }
    assert completed_actual_intervals([row], end) == ((row,) if power == 0.0 else ())


@pytest.mark.parametrize(
    "bounds",
    [
        {"original_start": "2026-11-09T00:00:00"},
        {"original_end": "2026-11-09T00:30:00"},
        {"original_end": "2026-11-09T00:25:00Z"},
    ],
)
def test_completed_actuals_refuse_damaged_native_bounds(bounds: dict[str, str]) -> None:
    row = {
        "start": "2026-11-09T00:00:00Z",
        "end": "2026-11-09T00:30:00Z",
        "power_kw": 0.4,
        "source_snapshot_id": 7,
        **bounds,
    }
    with pytest.raises(DamagedStoredDataError) as failure:
        completed_actual_intervals([row], datetime(2026, 11, 9, 1, tzinfo=UTC))
    assert failure.value.identity == 7
    assert failure.value.fault == "ValueError"


@pytest.mark.parametrize(
    ("damage", "clipped"),
    [(None, False), (None, True), ("missing_snapshot", True), ("missing_native_interval", True)],
)
def test_pinned_intraday_replay_uses_the_saved_native_interval(
    monkeypatch: pytest.MonkeyPatch, damage: str | None, clipped: bool
) -> None:
    system, plant = make_plant(monkeypatch)
    start, end = local_day_bounds(DAY, system.binding.timezone)
    actual = estimated_actuals(system, DAY, 0.4, start + timedelta(hours=12))
    configuration = plant.current_configuration
    assert configuration is not None
    native = actual.normalized_intervals[0]
    chosen_end = start + timedelta(minutes=15 if clipped else 30)
    provenance: dict[str, Any] = {
        "selection_policy": "native-estimated-actuals-coverage-v1",
        "source_snapshot_ids": [actual.pk],
        "source_segments": [],
        "source_intervals": [
            {
                "snapshot_id": actual.pk,
                "start": native["start"],
                "end": chosen_end.isoformat(),
                "original_start": native["start"],
                "original_end": native["end"],
            }
        ],
    }
    if damage == "missing_snapshot":
        provenance["source_snapshot_ids"].append(99999999)
    elif damage == "missing_native_interval":
        stored_again(actual, normalized_intervals=[])
    if damage is not None:
        with pytest.raises(ValueError, match="unavailable"):
            replay_composition(provenance, configuration, start, end)
        return
    replay = replay_composition(provenance, configuration, start, end)
    assert replay is not None
    composition, sources = replay
    assert sources == [actual]
    assert composition.prorated is clipped
    if clipped:
        assert composition.intervals[0]["original_end"] == native["end"]
    assert composition.intervals[0]["end"] == chosen_end.isoformat()


def test_pinned_forecast_replay_composes_the_named_snapshots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    snapshot = publish_snapshot(snapshot_for(system, DAY))
    start, end = local_day_bounds(DAY, system.binding.timezone)
    replay = replay_composition({"source_snapshot_ids": [snapshot.pk]}, configuration, start, end)
    assert replay is not None
    composition, sources = replay
    assert sources == [snapshot]
    assert composition.snapshot_ids == (snapshot.pk,)
    assert len(composition.intervals) == 48
