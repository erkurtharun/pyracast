from datetime import UTC, date, datetime, time, timedelta

from pyracast.forecast_method.contract import Member
from pyracast.update_clock import is_morning

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
CYCLES = {
    Member.ICON_GLOBAL: (0,),
    Member.GFS: (0,),
    Member.AIFS025: (0, 18),
    Member.IFS025: (18,),
}
PREVIOUS_CYCLE = {Member.ICON_GLOBAL: 18}
# Inferred provider publication lags from the observed morning runs.
AVAILABLE_AFTER = {
    Member.ICON_GLOBAL: timedelta(hours=5),
    Member.GFS: timedelta(hours=5, minutes=30),
    Member.AIFS025: timedelta(hours=6, minutes=30),
    Member.IFS025: timedelta(hours=8),
}


def cycle_at(day: date, cycle: int) -> datetime:
    return datetime.combine(day, time(cycle), UTC)


def gate_run(member: Member, slot: datetime) -> datetime:
    available = slot.astimezone(UTC) - AVAILABLE_AFTER[member]
    return max(
        cycle_at(day, cycle)
        for day in (available.date() - DAY, available.date())
        for cycle in CYCLES[member]
        if cycle_at(day, cycle) <= available
    )


def run_relation(run: datetime, target: date) -> tuple[int, int]:
    utc_run = run.astimezone(UTC)
    return utc_run.hour, (target - utc_run.date()).days


def previous_run(member: Member, slot: datetime) -> datetime | None:
    cycle = PREVIOUS_CYCLE.get(member)
    return None if cycle is None else cycle_at(gate_run(member, slot).date() - DAY, cycle)


def target_candidates(member: Member, slot: datetime, target: date) -> tuple[datetime, ...]:
    gate = gate_run(member, slot)
    floor = cycle_at(target - 2 * DAY, 0)
    if gate <= floor:
        if (
            gate == floor
            and is_morning(slot)
            and (previous := previous_run(member, slot)) is not None
        ):
            return (gate, previous)
        return (gate,)
    earlier = (
        run
        for offset in range((gate.date() - floor.date()).days, -1, -1)
        for cycle in reversed(CYCLES[member])
        if floor < (run := cycle_at(floor.date() + offset * DAY, cycle)) < gate
    )
    return (gate, *earlier, floor)


def history_candidates(
    member: Member, slot: datetime, day: date, tomorrow: date
) -> tuple[datetime, ...]:
    cycle, lead = run_relation(gate_run(member, slot), tomorrow)
    return tuple(dict.fromkeys((cycle_at(day - lead * DAY, cycle), cycle_at(day - 2 * DAY, 0))))
