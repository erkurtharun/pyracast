from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from django.db.models import Exists, F, Q, QuerySet, Subquery
from django.db.models.functions import Coalesce

from pyracast.hosted_weather.models import (
    DEFAULT_HISTORY_LOAD_CALLS,
    DEFAULT_HISTORY_MONTHLY_CALLS,
    OPEN_WEATHER_HISTORY_STATUSES,
    WeatherHistoryHold,
    WeatherHistoryLoad,
    WeatherHistorySettings,
    WeatherHistoryStatus,
)
from pyracast.method_forecasts.weather_history_planning import (
    WeatherHistoryQuote,
    delivery_items,
    quote_weather_history,
)
from pyracast.method_forecasts.weather_history_spending import (
    allowance_used,
    history_hold,
    next_month_start,
)
from pyracast.plants.models import Plant, active_plant
from pyracast.regions.models import approved_at_current_revision

ACCESS_REFUSED = "provider_access_denied"


@dataclass(frozen=True)
class WeatherHistoryBudget:
    calls_per_load: int
    calls_per_month: int
    calls_used: int
    resets_at: datetime

    @property
    def remaining(self) -> int:
        return max(0, self.calls_per_month - self.calls_used)


def history_budget(now: datetime) -> WeatherHistoryBudget:
    limits = (
        WeatherHistorySettings.objects.filter(pk=1)
        .values_list("calls_per_load", "calls_per_month")
        .first()
    )
    load, month = limits or (DEFAULT_HISTORY_LOAD_CALLS, DEFAULT_HISTORY_MONTHLY_CALLS)
    return WeatherHistoryBudget(load, month, allowance_used(now), next_month_start(now))


def _open_current_loads() -> QuerySet[WeatherHistoryLoad]:
    return WeatherHistoryLoad.objects.filter(
        active_plant("plant__"),
        approved_at_current_revision("plant__region__"),
        region_revision=F("plant__region__revision"),
        status__in=OPEN_WEATHER_HISTORY_STATUSES,
    )


def stopped_history_loads() -> QuerySet[WeatherHistoryLoad]:
    return (
        _open_current_loads()
        .alias(access_refused=Exists(WeatherHistoryHold.objects.filter(pk=1, access_refused=True)))
        .filter(Q(status=WeatherHistoryStatus.STOPPED) | Q(access_refused=True))
    )


def stopped_history_reasons() -> dict[int, str]:
    loads = stopped_history_loads().annotate(
        history_access_refused=Exists(WeatherHistoryHold.objects.filter(pk=1, access_refused=True))
    )
    return {
        region_id: ACCESS_REFUSED if refused else reason
        for region_id, reason, refused in loads.values_list(
            "plant__region_id", "stop_reason", "history_access_refused"
        )
    }


def limited_history_regions(now: datetime) -> list[int]:
    cap = WeatherHistorySettings.objects.filter(pk=1).values("calls_per_load")
    limited = (
        _open_current_loads()
        .filter(
            status=WeatherHistoryStatus.LIMIT,
            calls__gte=Coalesce(Subquery(cap), DEFAULT_HISTORY_LOAD_CALLS),
        )
        .select_related("plant__region", "plant__current_configuration")
    )
    return [load.plant.region_id for load in limited if delivery_items(load, load.plant, now)]


type PreparationState = Literal[
    "queued",
    "loading",
    "next_attempt",
    "waiting",
    "load_limit",
    "month_limit",
    "stopped",
    "ready",
    "not_needed",
]


@dataclass(frozen=True)
class WeatherHistoryProgress:
    state: PreparationState
    total: int = 0
    ready: int = 0
    unavailable: int = 0
    calls: int = 0
    available_at: datetime | None = None
    stop_reason: str = ""
    load_id: int | None = None


def weather_history_progress(plant: Plant | None, now: datetime) -> WeatherHistoryProgress:
    if plant is None:
        return WeatherHistoryProgress("not_needed")
    quote = quote_weather_history(plant, now)
    latest = (
        WeatherHistoryLoad.objects.filter(plant=plant, region_revision=plant.region.revision)
        .order_by("-created_at", "-pk")
        .first()
    )
    current = latest if latest and latest.status in OPEN_WEATHER_HISTORY_STATUSES else None
    state, available_at, reason = _preparation_state(quote, current, now)
    return WeatherHistoryProgress(
        state,
        quote.total,
        quote.ready,
        quote.unavailable,
        latest.calls if latest else 0,
        available_at,
        reason,
        current.pk if current else None,
    )


def _preparation_state(
    quote: WeatherHistoryQuote, load: WeatherHistoryLoad | None, now: datetime
) -> tuple[PreparationState, datetime | None, str]:
    if load is not None:
        hold = history_hold()
        if hold.access_refused:
            return "stopped", None, ACCESS_REFUSED
        if load.status == WeatherHistoryStatus.STOPPED:
            return "stopped", None, load.stop_reason
        if load.status == WeatherHistoryStatus.LOADING and (
            load.lease_expires_at is not None and load.lease_expires_at > now
        ):
            return "loading", None, ""
        if load.status == WeatherHistoryStatus.LIMIT and delivery_items(load, load.plant, now):
            budget = history_budget(now)
            if load.calls >= budget.calls_per_load:
                return "load_limit", None, ""
            if not budget.remaining:
                return "month_limit", budget.resets_at, ""
        delays = (load.next_attempt_at, hold.until)
        if quote.planned and (future := [until for until in delays if until and until > now]):
            return "next_attempt", max(future), ""
    if quote.planned:
        return "queued", None, ""
    if quote.deferred_until is not None:
        return "next_attempt", quote.deferred_until, ""
    if quote.waiting:
        return "waiting", None, ""
    return ("ready" if quote.total else "not_needed"), None, ""
