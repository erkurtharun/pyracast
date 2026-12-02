from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta

from pyracast.openmeteo.series import Model

LEADING_GAP: Mapping[Model, timedelta] = {
    Model.ICON_GLOBAL: timedelta(),
    Model.GFS_GLOBAL: timedelta(),
    Model.ECMWF_IFS025: timedelta(hours=1),
    Model.ECMWF_AIFS025_SINGLE: timedelta(hours=3),
}
SETTLED_AFTER = timedelta(hours=24)


def recovery_window_open(run_time: datetime, fetched_at: datetime, *, before: datetime) -> bool:
    return fetched_at < before and fetched_at - run_time < SETTLED_AFTER


def awaits_completion(
    model: Model,
    run_time: datetime,
    fetched_at: datetime,
    missing_daylight: Iterable[datetime],
    *,
    before: datetime,
) -> bool:
    first = run_time + LEADING_GAP[model]
    end = run_time + timedelta(hours=72)
    return recovery_window_open(run_time, fetched_at, before=before) and any(
        first <= hour < end for hour in missing_daylight
    )
