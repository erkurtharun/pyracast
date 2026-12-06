from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum, auto
from uuid import UUID

from django.db import transaction

from pyracast.background.deadlines import PROVIDER_REQUEST
from pyracast.background.lease import owns, release
from pyracast.hosted_weather.models import (
    WeatherHistoryAllowance,
    WeatherHistoryHold,
    WeatherHistoryLoad,
    WeatherHistorySettings,
    WeatherHistoryStatus,
    WeatherHistoryStop,
)
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.selection import history_item_key
from pyracast.plants.models import Plant

from .retrospective_throttle import in_update_window, live_priority
from .weather_history_attempts import MAX_FAILURES, DeliveryOutcome, delivery_retry_at
from .weather_history_planning import delivery_scope, item_in_scope, item_version
from .weather_history_spending import hold_blocks, month_start
from .weather_history_state import cancel_load, lock_history_plant

MINIMUM_REQUEST_LEASE = PROVIDER_REQUEST + timedelta(seconds=10)


@dataclass(frozen=True)
class LoadIdentity:
    load_id: int
    plant_id: int
    region_id: int
    tenant_id: int

    @classmethod
    def for_load(cls, load_id: int) -> LoadIdentity | None:
        scope = (
            WeatherHistoryLoad.objects.filter(pk=load_id)
            .values_list("plant_id", "plant__region_id", "plant__region__tenant_id")
            .first()
        )
        return None if scope is None else cls(load_id, *scope)

    def lock(self) -> tuple[WeatherHistoryLoad, Plant] | None:
        plant = lock_history_plant(self.tenant_id, self.region_id, self.plant_id)
        if plant is None:
            return None
        load = (
            WeatherHistoryLoad.objects.select_for_update()
            .filter(pk=self.load_id, plant=plant)
            .first()
        )
        return None if load is None else (load, plant)


@dataclass(frozen=True)
class ReservedCall:
    version: int
    started_at: datetime


class ReservationDecision(Enum):
    SKIP = auto()
    PAUSE = auto()
    LIMIT = auto()
    LOST = auto()


def request_fits_lease(expires: datetime | None, now: datetime) -> bool:
    return expires is not None and expires - now >= MINIMUM_REQUEST_LEASE


def _request_closed(
    load: WeatherHistoryLoad,
    hold: WeatherHistoryHold,
    sampled: datetime,
    within_actor_time: Callable[[], bool],
) -> bool:
    return (
        in_update_window(sampled)
        or hold_blocks(hold, sampled)
        or not within_actor_time()
        or not request_fits_lease(load.lease_expires_at, sampled)
    )


def _limit(load: WeatherHistoryLoad, now: datetime, outcome: DeliveryOutcome) -> None:
    load.status = WeatherHistoryStatus.LIMIT
    load.dispatched_at = None
    load.next_attempt_at = None
    if outcome is DeliveryOutcome.SUCCESSFUL:
        load.failures = 0
    elif outcome is DeliveryOutcome.UNCONFIRMED_REFUSALS:
        load.failures += 1
        if load.failures >= MAX_FAILURES:
            load.status = WeatherHistoryStatus.STOPPED
            load.stop_reason = WeatherHistoryStop.REQUEST_REFUSED
        else:
            load.next_attempt_at = delivery_retry_at(now, load.failures, None)
    release(load)
    load.save(
        update_fields=(
            "status",
            "stop_reason",
            "dispatched_at",
            "next_attempt_at",
            "failures",
            "lease_token",
            "lease_expires_at",
        )
    )


def reserve_weather_call(
    load_id: int,
    token: UUID,
    item: HistoryItem,
    *,
    now: Callable[[], datetime],
    within_actor_time: Callable[[], bool] = lambda: True,
    delivery_outcome: DeliveryOutcome = DeliveryOutcome.NEUTRAL,
) -> ReservedCall | ReservationDecision:
    identity = LoadIdentity.for_load(load_id)
    if identity is None:
        return ReservationDecision.LOST
    with transaction.atomic(durable=True):
        locked = identity.lock()
        if locked is None:
            return ReservationDecision.LOST
        load, plant = locked
        sampled = now()
        if not owns(load, token, WeatherHistoryStatus.LOADING, sampled):
            return ReservationDecision.LOST
        if not request_fits_lease(load.lease_expires_at, sampled) or not within_actor_time():
            return ReservationDecision.PAUSE

        scope = delivery_scope(load, plant, sampled)
        if scope is None:
            cancel_load(load, sampled)
            return ReservationDecision.LOST
        if not item_in_scope(scope, load, item):
            return ReservationDecision.SKIP
        hold = WeatherHistoryHold.objects.select_for_update().get(pk=1)
        if hold_blocks(hold, now()):
            return ReservationDecision.PAUSE
        settings = WeatherHistorySettings.objects.select_for_update().get(pk=1)
        return _reserve(load, item, now, within_actor_time, hold, settings, delivery_outcome)


def _reserve(
    load: WeatherHistoryLoad,
    item: HistoryItem,
    now: Callable[[], datetime],
    within_actor_time: Callable[[], bool],
    hold: WeatherHistoryHold,
    settings: WeatherHistorySettings,
    delivery_outcome: DeliveryOutcome,
) -> ReservedCall | ReservationDecision:
    while True:
        sampled = now()
        if _request_closed(load, hold, sampled, within_actor_time) or live_priority(sampled):
            return ReservationDecision.PAUSE
        month = month_start(sampled)
        allowance, _ = WeatherHistoryAllowance.objects.select_for_update().get_or_create(
            month=month
        )
        version = item_version(load, item, now())
        if version is None:
            return ReservationDecision.SKIP
        if live_priority(now()):
            return ReservationDecision.PAUSE
        sampled = now()
        if _request_closed(load, hold, sampled, within_actor_time):
            return ReservationDecision.PAUSE
        if month != month_start(sampled):
            continue
        if load.calls >= settings.calls_per_load or allowance.calls >= settings.calls_per_month:
            _limit(load, sampled, delivery_outcome)
            return ReservationDecision.LIMIT
        with transaction.atomic():
            WeatherHistoryAllowance.objects.filter(pk=allowance.pk).update(
                calls=allowance.calls + 1
            )
            set_aside = load.set_aside.copy()
            if version > 1:
                key = history_item_key(item)
                set_aside[key] = {**set_aside.get(key, {}), "recovered_at": sampled.isoformat()}
            WeatherHistoryLoad.objects.filter(pk=load.pk).update(
                calls=load.calls + 1, set_aside=set_aside
            )
            final = now()
            if _request_closed(load, hold, final, within_actor_time):
                transaction.set_rollback(True)
                return ReservationDecision.PAUSE
            if month != month_start(final):
                transaction.set_rollback(True)
                continue
        return ReservedCall(version, final)
