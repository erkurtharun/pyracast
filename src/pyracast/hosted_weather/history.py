import re
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx
from django.db import connection
from django.db.transaction import TransactionManagementError

from pyracast.openmeteo.access import Access, Mode
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.fetch import fetch_by_lead, fetch_run
from pyracast.openmeteo.series import Model, ModelSeries, Point
from pyracast.plants.models import Plant
from pyracast.provider_retry import rate_limit_retry_after, retry_delay

from .models import HostedRun
from .plan import LEAD_DAYS, HistoryItem, Kind, history_plan
from .points import coordinate_decimal, rounded_point
from .store import store_series

ACCESS_FAILURES = frozenset({"provider_access_denied", "paid_mode_required", "invalid_api_key"})
NUMBER = re.compile(r"(?<![\w.])[+-]?[0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?(?![\w.])")


@dataclass(frozen=True)
class HistoryFailure:
    model: Model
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
    incomplete: list[HistoryFailure] = field(default_factory=list)
    stopped: str | None = None
    reason: str = ""

    def as_json(self) -> dict[str, object]:
        payload = asdict(self)
        del payload["reason"]
        return payload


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
    region = plant.region
    point = rounded_point(region.latitude, region.longitude)
    plan = history_plan(first_day, ZoneInfo(region.timezone), until)
    held = set(
        HostedRun.objects.filter(
            latitude=coordinate_decimal(point.latitude),
            longitude=coordinate_decimal(point.longitude),
            mode=access.mode,
        ).values_list("model", "kind", "first_hour")
    )
    pending = [item for item in plan if (item.model, item.kind, item.window.start) not in held]
    report = LoadReport(
        access.mode,
        plant.pk,
        len(pending),
        len(plan) - len(pending),
        dict(Counter(item.model for item in pending)),
        dict(Counter(item.kind for item in pending)),
    )
    if dry_run:
        return report
    if report.planned > max_calls:
        report.stopped = "call_budget_exceeded"
        return report

    for index, item in enumerate(pending, 1):
        _load_item(item, access, point, now, sleep, transport, max_calls, report)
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
) -> None:
    try:
        series = _fetch_with_retries(item, access, point, now, sleep, transport, max_calls, report)
        if store_series(item, series, point) == "stored":
            report.stored += 1
        else:
            report.held += 1
    except OpenMeteoError as error:
        reason = _safe_reason(error.reason or "", point)
        if error.code == "provider_refused" and error.status_code == 400:
            report.refused.append(_failure(item, reason or error.code))
        else:
            report.stopped = error.code
            report.reason = reason


def _fetch_with_retries(
    item: HistoryItem,
    access: Access,
    point: Point,
    now: Callable[[], datetime],
    sleep: Callable[[float], None],
    transport: httpx.BaseTransport | None,
    max_calls: int,
    report: LoadReport,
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
            if not error.retryable or attempt == 2:
                raise
            if report.calls < max_calls:
                retry_after = error.retry_after_seconds
                if error.status_code == 429:
                    retry_after = rate_limit_retry_after(retry_after)
                sleep(retry_delay(attempt, retry_after).total_seconds())
            attempt += 1
    raise OpenMeteoError("call_budget_exceeded", retryable=False)


def _failure(item: HistoryItem, reason: str) -> HistoryFailure:
    return HistoryFailure(item.model, item.window.start.isoformat(), reason)


def _safe_reason(reason: str, point: Point) -> str:
    text = reason.lower()
    if any(label in text for label in ("://", "apikey", "latitude", "longitude")):
        return ""
    coordinates = {point.latitude, point.longitude}
    return "" if any(float(number) in coordinates for number in NUMBER.findall(text)) else reason
