from datetime import UTC, date, datetime, timedelta

import pytest


@pytest.mark.parametrize(
    ("hour", "minute", "runs", "leads"),
    [
        (0, 10, (-24, -24, -24, -30), (2, 2, 2, 3)),
        (5, 50, (0, 0, -6, -6), (1, 1, 2, 2)),
        (6, 50, (0, 0, 0, -6), (1, 1, 1, 2)),
        (19, 40, (0, 0, 0, -6), (1, 1, 1, 2)),
    ],
)
def test_gate_runs_follow_the_plant_update_time(
    hour: int, minute: int, runs: tuple[int, ...], leads: tuple[int, ...]
) -> None:
    from pyracast.forecast_method.contract import Member
    from pyracast.method_forecasts.gate import gate_run, run_relation

    midnight = datetime(2026, 11, 28, tzinfo=UTC)
    slot = midnight.replace(hour=hour, minute=minute)
    members = (Member.ICON_GLOBAL, Member.GFS, Member.AIFS025, Member.IFS025)
    for member, offset, lead in zip(members, runs, leads, strict=True):
        run = gate_run(member, slot)
        assert run == midnight + timedelta(hours=offset)
        assert run_relation(run, date(2026, 11, 29)) == (run.hour, lead)
        assert run_relation(run, date(2026, 11, 30)) == (run.hour, lead + 1)


@pytest.mark.parametrize(
    ("model", "cycle", "lag_minutes"),
    [
        ("icon_global", 0, 300),
        ("gfs_global", 0, 330),
        ("ecmwf_aifs025_single", 0, 390),
        ("ecmwf_aifs025_single", 18, 390),
        ("ecmwf_ifs025", 18, 480),
    ],
)
def test_gate_includes_a_cycle_at_its_publication_boundary(
    model: str, cycle: int, lag_minutes: int
) -> None:
    from pyracast.forecast_method.contract import Member
    from pyracast.method_forecasts.gate import gate_run

    run = datetime(2026, 11, 28, cycle, tzinfo=UTC)
    boundary = run + timedelta(minutes=lag_minutes)
    assert gate_run(Member(model), boundary) == run
    assert gate_run(Member(model), boundary - timedelta(seconds=1)) < run


def test_fallback_cycles_stop_at_the_target_days_two_day_floor() -> None:
    from pyracast.forecast_method.contract import Member
    from pyracast.method_forecasts.gate import target_candidates

    slot = datetime(2026, 11, 28, 6, 50, tzinfo=UTC)
    assert target_candidates(Member.AIFS025, slot, date(2026, 11, 29)) == (
        datetime(2026, 11, 28, tzinfo=UTC),
        datetime(2026, 11, 27, 18, tzinfo=UTC),
        datetime(2026, 11, 27, tzinfo=UTC),
    )
    assert target_candidates(Member.AIFS025, slot, date(2026, 11, 30)) == (
        datetime(2026, 11, 28, tzinfo=UTC),
    )


@pytest.mark.parametrize(
    ("hour", "minute", "target_day", "models", "run_day"),
    [
        (6, 50, 30, ("ecmwf_ifs025",), 27),
        (5, 50, 30, ("ecmwf_ifs025", "ecmwf_aifs025_single"), 27),
        (0, 10, 29, ("ecmwf_ifs025",), 26),
    ],
)
def test_the_gate_run_is_kept_even_when_it_precedes_the_fallback_floor(
    hour: int, minute: int, target_day: int, models: tuple[str, ...], run_day: int
) -> None:
    from pyracast.forecast_method.contract import Member
    from pyracast.method_forecasts.gate import target_candidates

    slot = datetime(2026, 11, 28, hour, minute, tzinfo=UTC)
    target = date(2026, 11, target_day)
    candidates = (datetime(2026, 11, run_day, 18, tzinfo=UTC),)
    assert tuple(target_candidates(Member(model), slot, target) for model in models) == (
        candidates,
    ) * len(models)
