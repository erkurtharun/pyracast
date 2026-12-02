from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Literal

import pytest

from tests.support.method_issues import SLOT

if TYPE_CHECKING:
    from pyracast.method_forecasts.assemble import StoredWeather

TODAY = SLOT.date()
TOMORROW = TODAY + timedelta(days=1)
AFTER = TODAY + timedelta(days=2)


def weather(
    pk: int,
    first: datetime,
    *,
    kind: Literal["single_run", "fixed_24h"] = "single_run",
    missing: tuple[str, int] | None = None,
    fetched: datetime = SLOT,
) -> StoredWeather:
    from pyracast.forecast_method.contract import Member, WeatherHour
    from pyracast.method_forecasts.assemble import StoredWeather

    hours = tuple(
        WeatherHour(
            first + timedelta(hours=index),
            None if missing == ("ghi", index) else 400.0,
            None if missing == ("dni", index) else 500.0,
            None if missing == ("dhi", index) else 100.0,
            None if missing == ("temperature", index) else 15.0,
            None,
        )
        for index in range(72 if kind == "single_run" else 24)
    )
    return StoredWeather(
        id=pk,
        member=Member.ICON_GLOBAL,
        kind=kind,
        initialised_at=first if kind == "single_run" else None,
        hours=hours,
        fetched_at=fetched,
        sha256=f"{pk:064x}",
        elevation_m=1000,
    )


def test_one_run_preserves_local_midnights_for_both_target_days() -> None:
    from pyracast.forecast_method.contract import Site
    from pyracast.method_forecasts.assemble import select_targets

    row = weather(1, datetime(2026, 11, 28, tzinfo=UTC))
    targets = select_targets(Site(39, 35, 1000), "Europe/Istanbul", SLOT, (TOMORROW, AFTER), (row,))
    assert tuple(run.day for run in targets) == (TOMORROW, AFTER)
    assert targets[0].hours == row.hours[21:45]
    assert targets[1].hours == row.hours[45:69]


@pytest.mark.parametrize(
    ("missing", "chosen"),
    [
        (("ghi", 32), 2),
        (("dni", 32), 2),
        (("dhi", 32), 2),
        (("temperature", 32), 2),
        (("ghi", 22), 1),
        (None, 1),
    ],
)
def test_daylight_requires_all_radiation_components_and_temperature(
    missing: tuple[str, int] | None, chosen: int
) -> None:
    from pyracast.forecast_method.contract import Site
    from pyracast.method_forecasts.assemble import select_targets

    midnight = datetime(2026, 11, 28, tzinfo=UTC)
    gate = weather(1, midnight, missing=missing)
    fallback = weather(2, midnight - timedelta(days=1))
    too_old = weather(3, midnight - timedelta(days=2))
    selected = select_targets(
        Site(39, 35, 1000), "Europe/Istanbul", SLOT, (TOMORROW,), (too_old, fallback, gate)
    )
    assert len(selected) == 1
    assert selected[0].initialised_at == (gate if chosen == 1 else fallback).initialised_at
    assert (
        select_targets(Site(39, 35, 1000), "Europe/Istanbul", SLOT, (TOMORROW,), (too_old,)) == ()
    )


def test_history_uses_the_gate_relation_and_retains_fixed_lead_gaps() -> None:
    from pyracast.forecast_method.contract import DatedFacts, PlantFacts, Site
    from pyracast.method_forecasts.assemble import assemble, history_digest

    midnight = datetime(2026, 11, 28, tzinfo=UTC)
    rows = (
        weather(1, midnight - timedelta(days=3)),
        weather(2, midnight - timedelta(days=2)),
        weather(3, midnight - timedelta(days=1), fetched=SLOT + timedelta(seconds=1)),
        weather(4, midnight - timedelta(days=5), kind="fixed_24h"),
        weather(5, midnight - timedelta(days=4), kind="fixed_24h", missing=("ghi", 12)),
    )
    history_start = date(2026, 11, 24)
    plant = PlantFacts(Site(39, 35, 1000), "Europe/Istanbul", (DatedFacts(history_start, 92, 70),))
    result = assemble(plant, SLOT, history_start, rows, (), as_of=SLOT)
    selected = {run.day: run for run in result.history}
    fixed = selected[history_start]
    assert fixed.kind == "fixed_24h"
    assert fixed.hours[:3] == rows[3].hours[21:]
    assert fixed.hours[3:] == rows[4].hours[:21]
    assert fixed.hours[15].ghi_wm2 is None
    assert selected[TODAY - timedelta(days=2)].initialised_at == rows[0].initialised_at
    assert selected[TODAY].initialised_at == rows[1].initialised_at
    reordered = assemble(plant, SLOT, history_start, tuple(reversed(rows)), (), as_of=SLOT)
    assert history_digest(result.history) == history_digest(reordered.history)
    assert result == reordered
    same_day = assemble(plant, SLOT, history_start, rows, (), as_of=SLOT, target_days=(TODAY,))
    assert same_day.history == tuple(run for run in result.history if run.day < TODAY)


def test_local_days_follow_clock_changes_and_require_whole_utc_hours() -> None:
    from pyracast.method_forecasts.assemble import hours_on

    assert len(hours_on(date(2026, 3, 29), "Europe/Berlin")) == 23
    assert len(hours_on(date(2026, 10, 25), "Europe/Berlin")) == 25
    with pytest.raises(ValueError, match="whole-hour UTC offsets"):
        hours_on(TOMORROW, "Asia/Kathmandu")


def test_canonical_json_rejects_unsupported_values() -> None:
    from pyracast.method_forecasts.assemble import canonical_json

    with pytest.raises(TypeError, match="object"):
        canonical_json({"unexpected": object()})
