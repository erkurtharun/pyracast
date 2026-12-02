import re
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import numpy as np
from django.db import connection
from django.db.transaction import TransactionManagementError

from pyracast.forecast_method.contract import Site
from pyracast.forecast_method.sun import daylight_hours
from pyracast.openmeteo.access import Access, Mode
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.fetch import fetch_by_lead, fetch_run
from pyracast.openmeteo.series import Model, ModelSeries, Point
from pyracast.plants.models import Plant
from pyracast.provider_retry import rate_limit_retry_after, retry_delay

from .completeness import awaits_completion, recovery_window_open
from .models import HostedRun
from .plan import LEAD_DAYS, HistoryItem, Kind, history_plan
from .points import coordinate_decimal, rounded_point
from .store import store_series

ACCESS_FAILURES = frozenset({"provider_access_denied", "paid_mode_required", "invalid_api_key"})


@dataclass(frozen=True)
class HistoryFailure:
    model: Model
    kind: Kind
    first_hour: str
    reason: str


@dataclass
class LoadReport:
    mode: Mode
    plant: int
    planned: int
    held: int
    by_model: dict[Model, int]
    by_kind: dict[Kind, int]
    stored: int = 0
    calls: int = 0
    refused: list[HistoryFailure] = field(default_factory=list)
    stopped: str | None = None

    def as_json(self) -> dict[str, object]:
        return asdict(self)


def _missing_daylight(row: HostedRun, point: Point) -> Iterator[datetime]:
    missing = tuple(
        row.first_hour + timedelta(hours=index)
        for index, values in enumerate(
            zip(row.ghi, row.dni, row.dhi, row.temperature_2m, strict=True)
        )
        if None in values
    )
    if missing:
        site = Site(point.latitude, point.longitude, row.elevation_m)
        epochs = np.array([int(hour.timestamp()) for hour in missing], dtype="datetime64[s]")
        for hour, sun_up in zip(missing, daylight_hours(site, epochs), strict=True):
            if sun_up:
                yield hour


def _next_version(row: HostedRun, point: Point, before: datetime) -> int | None:
    if row.run_time is not None and awaits_completion(
        Model(row.model), row.run_time, row.fetched_at, _missing_daylight(row, point), before=before
    ):
        return row.version + 1
    return None


def _pending_items(
    plan: tuple[HistoryItem, ...], point: Point, mode: Mode, before: datetime
) -> list[tuple[HistoryItem, int]]:
    if not plan:
        return []
    keys = {(item.model, item.kind, item.window.start) for item in plan}
    hours = [item.window.start for item in plan]
    run_key = ("model", "kind", "first_hour")
    rows = (
        HostedRun.objects.filter(
            latitude=coordinate_decimal(point.latitude),
            longitude=coordinate_decimal(point.longitude),
            mode=mode,
            first_hour__range=(min(hours), max(hours)),
        )
        .order_by(*run_key, "-version")
        .distinct(*run_key)
        .only(*run_key, "version", "run_time", "fetched_at")
    )
    held: dict[tuple[str, str, datetime], int | None] = {}
    eligible_ids: list[int] = []
    for row in rows.iterator(chunk_size=100):
        key = (row.model, row.kind, row.first_hour)
        if key not in keys:
            continue
        held[key] = None
        if row.run_time is not None and recovery_window_open(
            row.run_time, row.fetched_at, before=before
        ):
            eligible_ids.append(row.pk)
    eligible = HostedRun.objects.filter(pk__in=eligible_ids).only(
        *run_key,
        "version",
        "run_time",
        "fetched_at",
        "elevation_m",
        "ghi",
        "dni",
        "dhi",
        "temperature_2m",
    )
    for row in eligible.iterator(chunk_size=100):
        held[row.model, row.kind, row.first_hour] = _next_version(row, point, before)
    return [
        (item, version)
        for item in plan
        if (version := held.get((item.model, item.kind, item.window.start), 1)) is not None
    ]


def load_history(
    plant: Plant,
    first_day: date,
    until: datetime,
    *,
    access: Access,
    now: Callable[[], datetime],
    sleep: Callable[[float], None],
    transport: httpx.BaseTransport | None = None,
    max_calls: int,
    dry_run: bool,
    progress: Callable[[LoadReport], None] | None = None,
) -> LoadReport:
    if not connection.get_autocommit():
        raise TransactionManagementError("Weather history needs an autocommit connection.")
    started = now()
    region = plant.region
    point = rounded_point(region.latitude, region.longitude)
    plan = history_plan(first_day, ZoneInfo(region.timezone), until)
    pending = _pending_items(plan, point, access.mode, started)
    report = LoadReport(
        access.mode,
        plant.pk,
        len(pending),
        len(plan) - len(pending),
        dict(Counter(item.model for item, _ in pending)),
        dict(Counter(item.kind for item, _ in pending)),
    )
    if dry_run:
        return report
    if report.planned > max_calls:
        report.stopped = "call_budget_exceeded"
        return report

    for index, (item, version) in enumerate(pending, 1):
        _load_item(item, access, point, now, sleep, transport, max_calls, report, version=version)
        if report.stopped:
            break
        if progress is not None and index % 100 == 0:
            progress(report)
    return report


def _load_item(
    item: HistoryItem,
    access: Access,
    point: Point,
    now: Callable[[], datetime],
    sleep: Callable[[float], None],
    transport: httpx.BaseTransport | None,
    max_calls: int,
    report: LoadReport,
    *,
    version: int,
) -> None:
    try:
        series = _fetch_with_retries(
            item,
            access,
            point,
            now,
            sleep,
            transport,
            max_calls,
            report,
            attempts=1 if version > 1 else 3,
        )
        if store_series(item, series, point, version=version) == "stored":
            report.stored += 1
        else:
            report.held += 1
    except OpenMeteoError as error:
        if error.status_code == 400 and error.reason is not None:
            reason = _safe_reason(error.reason) or error.code
            report.refused.append(
                HistoryFailure(item.model, item.kind, item.window.start.isoformat(), reason)
            )
        else:
            report.stopped = error.code


def _fetch_with_retries(
    item: HistoryItem,
    access: Access,
    point: Point,
    now: Callable[[], datetime],
    sleep: Callable[[float], None],
    transport: httpx.BaseTransport | None,
    max_calls: int,
    report: LoadReport,
    *,
    attempts: int,
) -> ModelSeries:
    attempt = 0
    while report.calls < max_calls:
        report.calls += 1
        try:
            if item.run_time is not None:
                return fetch_run(
                    access,
                    item.model,
                    point,
                    item.run_time,
                    item.window,
                    now=now,
                    transport=transport,
                )
            return fetch_by_lead(
                access,
                item.model,
                point,
                item.window,
                LEAD_DAYS[item.kind],
                now=now,
                transport=transport,
            )
        except OpenMeteoError as error:
            if not error.retryable or attempt == attempts - 1:
                raise
            if report.calls < max_calls:
                retry_after = error.retry_after_seconds
                if error.status_code == 429:
                    retry_after = rate_limit_retry_after(retry_after)
                sleep(retry_delay(attempt, retry_after).total_seconds())
            attempt += 1
    raise OpenMeteoError("call_budget_exceeded", retryable=False)


def _safe_reason(reason: str) -> str:
    text = reason.lower()
    if any(label in text for label in ("://", "apikey", "latitude", "longitude")):
        return ""
    return "" if re.search(r"[0-9][.,][0-9]", text) else reason
