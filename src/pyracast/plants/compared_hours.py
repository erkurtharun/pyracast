from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import fsum, isfinite
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pyracast.plants.production import NativeProductionDay, NativeSlot


@dataclass(frozen=True, slots=True)
class ComparedHour:
    start: datetime
    end: datetime
    measured_energy_mwh: float | None
    predicted_energy_mwh: float | None
    provisional_production: bool

    @property
    def error_mwh(self) -> float | None:
        actual, forecast = self.measured_energy_mwh, self.predicted_energy_mwh
        return forecast - actual if actual is not None and forecast is not None else None


def _actual(
    slots: Sequence[NativeSlot], start: datetime, end: datetime
) -> tuple[float | None, bool]:
    cursor = start
    values: list[float] = []
    provisional = False
    for slot in slots:
        slot_end = slot.ends_at.astimezone(UTC)
        if slot_end <= start:
            continue
        slot_start = slot.starts_at.astimezone(UTC)
        if slot_start >= end:
            break
        value = slot.effective
        if slot_start != cursor or slot_end > end or value is None or value["quality"] == "invalid":
            return None, False
        values.append(value["energy_mwh"])
        provisional |= bool(value["provisional"])
        cursor = slot_end
    return (fsum(values), provisional) if cursor == end else (None, False)


def _forecast(value: object) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool) and isfinite(value):
        return float(value)
    return None


def compared_hours(
    intervals: Sequence[Mapping[str, Any]], production: NativeProductionDay
) -> tuple[ComparedHour, ...]:
    windows = tuple(
        (begin.astimezone(UTC), finish.astimezone(UTC))
        for begin, finish in production.daylight_windows
    )
    hours = []
    for interval in intervals:
        start = datetime.fromisoformat(interval["start"]).astimezone(UTC)
        end = datetime.fromisoformat(interval["end"]).astimezone(UTC)
        if end - start == timedelta(hours=1) and any(
            begin < end and finish > start for begin, finish in windows
        ):
            actual, provisional = _actual(production.slots, start, end)
            hours.append(
                ComparedHour(start, end, actual, _forecast(interval.get("energy_mwh")), provisional)
            )
    return tuple(sorted(hours, key=lambda hour: hour.start))


def hourly_accuracy(hours: Iterable[ComparedHour]) -> dict[str, int | float | None]:
    errors = [abs(error) for hour in hours if (error := hour.error_mwh) is not None]
    count = len(errors)
    try:
        average = fsum(errors) / count if count else None
    except OverflowError:
        largest = max(errors)
        average = largest * (fsum(error / largest for error in errors) / count)
    return {"matched_hours": count, "hourly_mae_mwh": average}
