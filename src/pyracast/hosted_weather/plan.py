from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pyracast.openmeteo.series import HourWindow, Model, validate_utc_hour

# The archive refused every earlier named run of these four models.
SINGLE_RUNS_FROM = datetime(2026, 4, 2, tzinfo=UTC)
DAY = timedelta(days=1)
FIXED_THROUGH = SINGLE_RUNS_FROM.date() + 2 * DAY
EVENING_MODELS = (Model.ECMWF_IFS025, Model.ECMWF_AIFS025_SINGLE)
type Kind = Literal["single_run", "fixed_24h", "fixed_48h"]
KINDS: tuple[Kind, ...] = ("single_run", "fixed_24h", "fixed_48h")
LEAD_DAYS: dict[Kind, int] = {"fixed_24h": 1, "fixed_48h": 2}
FIXED_PURCHASE_KINDS: tuple[Kind, ...] = ("fixed_24h", "fixed_48h")


@dataclass(frozen=True)
class HistoryItem:
    model: Model
    kind: Kind
    run_time: datetime | None
    window: HourWindow


def history_plan(first_day: date, zone: ZoneInfo, until: datetime) -> tuple[HistoryItem, ...]:
    validate_utc_hour(until)
    first_utc_day = datetime.combine(first_day, time.min, zone).astimezone(UTC).date()
    fixed: list[HistoryItem] = []
    for offset in range((FIXED_THROUGH - first_utc_day).days + 1):
        start = datetime.combine(first_utc_day + offset * DAY, time.min, UTC)
        window = HourWindow(start, start + DAY)
        fixed.extend(
            HistoryItem(model, kind, None, window)
            for model in Model
            for kind in FIXED_PURCHASE_KINDS
        )

    first_run_day = max(first_day, SINGLE_RUNS_FROM.date() + 2 * DAY) - 2 * DAY
    runs: list[HistoryItem] = []
    for offset in range((until.date() - first_run_day).days + 1):
        start = datetime.combine(first_run_day + offset * DAY, time.min, UTC)
        runs.extend(
            HistoryItem(model, "single_run", start, HourWindow(start, start + 3 * DAY))
            for model in Model
        )
        evening = start + timedelta(hours=18)
        if evening <= until:
            runs.extend(
                HistoryItem(model, "single_run", evening, HourWindow(evening, evening + 3 * DAY))
                for model in EVENING_MODELS
            )
    return (*fixed, *runs)
