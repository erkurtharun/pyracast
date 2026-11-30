import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal, TypedDict

import numpy as np
from pyracast.forecast_method.contract import (
    SUB_STEPS,
    BoolArray,
    ChainMatrices,
    DatedFacts,
    DayStatus,
    FloatArray,
    HourSource,
    Member,
    MemberRun,
    MeterHour,
    MethodInput,
    PlantFacts,
    Site,
    TimeArray,
    WeatherHour,
)
from pyracast.forecast_method.open_blend import world_hours

FIXTURES = Path(__file__).parents[1] / "fixtures" / "forecast_method"
FIRST_DAY = date(2026, 1, 1)


class RunRecord(TypedDict):
    day: str
    initialised_at: str | None
    kind: Literal["single_run", "fixed_24h", "fixed_48h"]


class WeatherRecord(TypedDict):
    days: list[RunRecord]
    starts: list[str]
    ghi: list[float | None]
    dni: list[float | None]
    dhi: list[float | None]
    temperature_c: list[float | None]
    wind_ms: list[float | None]


class PlantRecord(TypedDict):
    site: dict[str, float]
    timezone: str
    facts_by_date: list[dict[str, str | float]]


class MeterRecord(TypedDict):
    starts: list[str]
    energy_mwh: list[float]


class ExpectedHour(TypedDict):
    start: str
    power_mw: float | None
    source: HourSource


class ExpectedDay(TypedDict):
    day: str
    status: DayStatus
    members_used: list[Member]
    levels: dict[Member, float]
    blend_mwh: float | None
    analog_history_hours: int
    meter_days: int
    hours: list[ExpectedHour]


class Case(TypedDict):
    name: str
    slot_at: str
    target_days: list[str]
    meter_until: str
    target_members: dict[str, list[Member]]
    expected: list[ExpectedDay]


class ParityFixture(TypedDict):
    plant: PlantRecord
    members: dict[Member, WeatherRecord]
    meter: MeterRecord
    cases: list[Case]


def read_parity() -> ParityFixture:
    fixture: ParityFixture = json.loads(
        (FIXTURES / "open_blend_parity.json").read_text(encoding="utf-8")
    )
    return fixture


def case_inputs(fixture: ParityFixture, case: Case) -> MethodInput:
    plant_record = fixture["plant"]
    plant = PlantFacts(
        Site(**plant_record["site"]),
        plant_record["timezone"],
        tuple(
            DatedFacts(
                date.fromisoformat(str(row["first_day"])),
                float(row["dc_mw"]),
                float(row["export_limit_mw"]),
            )
            for row in plant_record["facts_by_date"]
        ),
    )
    targets = tuple(map(date.fromisoformat, case["target_days"]))
    runs, history = [], []
    for member in Member:
        weather = fixture["members"][member]
        for run in member_runs(member, weather):
            if run.day < targets[0]:
                history.append(run)
            elif member in case["target_members"].get(run.day.isoformat(), ()):
                runs.append(run)

    until = datetime.fromisoformat(case["meter_until"])
    meter = tuple(
        MeterHour(start, amount)
        for timestamp, amount in zip(
            fixture["meter"]["starts"], fixture["meter"]["energy_mwh"], strict=True
        )
        if (start := datetime.fromisoformat(timestamp)) + timedelta(hours=1) <= until
    )
    return MethodInput(
        plant,
        datetime.fromisoformat(case["slot_at"]),
        targets,
        tuple(runs),
        tuple(history),
        meter,
    )


def member_runs(member: Member, weather: WeatherRecord) -> tuple[MemberRun, ...]:
    hours = tuple(
        WeatherHour(datetime.fromisoformat(start), ghi, dni, dhi, temperature, wind)
        for start, ghi, dni, dhi, temperature, wind in zip(
            weather["starts"],
            weather["ghi"],
            weather["dni"],
            weather["dhi"],
            weather["temperature_c"],
            weather["wind_ms"],
            strict=True,
        )
    )
    return tuple(
        MemberRun(
            member,
            date.fromisoformat(row["day"]),
            datetime.fromisoformat(row["initialised_at"])
            if row["initialised_at"] is not None
            else None,
            row["kind"],
            hours[index * 24 : (index + 1) * 24],
        )
        for index, row in enumerate(weather["days"])
    )


def case_chains(
    inputs: MethodInput,
) -> tuple[BoolArray, FloatArray, dict[Member, ChainMatrices]]:
    starts: TimeArray = world_hours(inputs)
    with np.load(FIXTURES / "open_blend_chain.npz", allow_pickle=False) as fixture:
        positions = fixture["starts"].searchsorted(starts)
        np.testing.assert_array_equal(fixture["starts"][positions], starts)
        return (
            fixture["daylight"][positions],
            fixture["mid_elevation"][positions],
            {
                member: ChainMatrices(
                    fixture[f"{member}_power"][positions], fixture[f"{member}_clear"][positions]
                )
                for member in Member
            },
        )


def synthetic_day_inputs(
    history_days: int,
    meter: FloatArray,
    *,
    target_count: int = 1,
    night_missing: bool = False,
) -> MethodInput:
    slot_day = FIRST_DAY + timedelta(days=history_days)
    targets = tuple(slot_day + timedelta(days=lead + 1) for lead in range(target_count))
    plant = PlantFacts(Site(39, 35, 1000), "UTC", (DatedFacts(FIRST_DAY, 100, 70),))
    history = (synthetic_run(Member.ICON_GLOBAL, FIRST_DAY),)
    runs = tuple(
        synthetic_run(member, day, night_missing=night_missing)
        for member in (Member.ICON_GLOBAL, Member.IFS025)
        for day in targets
    )
    first = datetime.combine(FIRST_DAY, datetime.min.time(), UTC)
    readings = tuple(
        MeterHour(first + timedelta(hours=row), float(energy))
        for row, energy in enumerate(meter.flat)
        if np.isfinite(energy)
    )
    return MethodInput(
        plant,
        datetime.combine(slot_day, datetime.min.time(), UTC),
        targets,
        runs,
        history,
        readings,
    )


def synthetic_run(member: Member, day: date, *, night_missing: bool = False) -> MemberRun:
    start = datetime.combine(day, datetime.min.time(), UTC)
    return MemberRun(
        member,
        day,
        None,
        "fixed_24h",
        tuple(
            WeatherHour(start + timedelta(hours=hour), None, None, None, None, None)
            if night_missing and hour >= 20
            else WeatherHour(start + timedelta(hours=hour), 100, 100, 50, 20, 1)
            for hour in range(24)
        ),
    )


def sub_steps(hourly: FloatArray) -> FloatArray:
    return np.repeat(hourly.reshape(-1, 1), SUB_STEPS, axis=1)
