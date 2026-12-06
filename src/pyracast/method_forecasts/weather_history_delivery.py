import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from pyracast.background.admission import lock_admission
from pyracast.background.claims import claim_unless_contended
from pyracast.background.deadlines import LAST_REQUEST_START, LEASE
from pyracast.background.lease import held, owns, release, take
from pyracast.hosted_weather.fetching import fetch_history_item
from pyracast.hosted_weather.models import (
    HostedRunAbsence,
    WeatherHistoryHold,
    WeatherHistoryLoad,
    WeatherHistoryStatus,
    WeatherHistoryStop,
)
from pyracast.hosted_weather.plan import HistoryItem, run_published_at
from pyracast.hosted_weather.selection import history_item_key
from pyracast.hosted_weather.store import SeriesMismatch, store_series
from pyracast.openmeteo.access import Access, configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.series import ModelSeries, Point
from pyracast.plants.models import Plant

from .background_admission import BackgroundKind, mark_background_served, may_claim_background
from .retrospective_throttle import in_update_window
from .weather_history_attempts import MAX_FAILURES, DeliveryOutcome, delivery_retry_at
from .weather_history_planning import delivery_items, delivery_scope
from .weather_history_reservations import (
    LoadIdentity,
    ReservationDecision,
    request_fits_lease,
    reserve_weather_call,
)
from .weather_history_spending import history_hold, hold_blocks, month_start
from .weather_history_state import cancel_load

SLICE_CALLS = 20
PACE_SECONDS = 1.0
NAMED_RUN_GRACE = timedelta(hours=24)
ACCESS_FAILURES = frozenset({"provider_access_denied", "paid_mode_required", "invalid_api_key"})
UNREADABLE_FAILURES = frozenset(
    {"invalid_provider_schema", "unsafe_provider_response", "provider_response_too_large"}
)


@dataclass(frozen=True)
class DeliveryLease:
    identity: LoadIdentity
    load: WeatherHistoryLoad
    plant: Plant
    token: UUID


@dataclass
class SliceProgress:
    stored: bool = False
    succeeded: bool = False
    refused: list[HistoryItem] = field(default_factory=list)

    @property
    def outcome(self) -> DeliveryOutcome:
        if self.refused:
            return DeliveryOutcome.UNCONFIRMED_REFUSALS
        if self.succeeded:
            return DeliveryOutcome.SUCCESSFUL
        return DeliveryOutcome.NEUTRAL


def _claim(identity: LoadIdentity, now: Callable[[], datetime]) -> DeliveryLease | None:
    with transaction.atomic():
        lock_admission()
        locked = identity.lock()
        if locked is None:
            return None
        load, plant = locked
        sampled = now()
        if load.status not in (
            WeatherHistoryStatus.QUEUED,
            WeatherHistoryStatus.LIMIT,
            WeatherHistoryStatus.LOADING,
        ) or held(load, WeatherHistoryStatus.LOADING, sampled):
            return None
        if (
            (load.next_attempt_at is not None and load.next_attempt_at > sampled)
            or hold_blocks(history_hold(), sampled)
            or not may_claim_background(sampled, BackgroundKind.WEATHER, load.pk)
        ):
            WeatherHistoryLoad.objects.filter(pk=load.pk).update(dispatched_at=None)
            return None
        sampled = now()
        if delivery_scope(load, plant, sampled) is None:
            cancel_load(load, sampled)
            return None
        admitted = may_claim_background(now(), BackgroundKind.WEATHER, load.pk)
        sampled = now()
        if not admitted or in_update_window(sampled):
            WeatherHistoryLoad.objects.filter(pk=load.pk).update(dispatched_at=None)
            return None
        token = take(load, WeatherHistoryStatus.LOADING, sampled, LEASE)
        load.dispatched_at = None
        load.next_attempt_at = None
        load.save(
            update_fields=(
                "status",
                "attempts",
                "lease_token",
                "lease_expires_at",
                "dispatched_at",
                "next_attempt_at",
            )
        )
        mark_background_served(plant.pk, sampled)
        return DeliveryLease(identity, load, plant, token)


@contextmanager
def _leased_load(
    lease: DeliveryLease, now: Callable[[], datetime]
) -> Iterator[tuple[WeatherHistoryLoad, datetime] | None]:
    with transaction.atomic():
        locked = lease.identity.lock()
        sampled = now()
        if locked is None:
            yield None
            return
        load, plant = locked
        if not owns(load, lease.token, WeatherHistoryStatus.LOADING, sampled):
            yield None
            return
        if delivery_scope(load, plant, sampled) is None:
            cancel_load(load, sampled)
            yield None
            return
        sampled = now()
        yield (
            (load, sampled)
            if owns(load, lease.token, WeatherHistoryStatus.LOADING, sampled)
            else None
        )


def _complete(
    load: WeatherHistoryLoad,
    now: datetime,
    *,
    status: WeatherHistoryStatus,
    reason: str = "",
    retry_at: datetime | None = None,
) -> None:
    load.status = status
    load.stop_reason = reason
    load.finished_at = now if status == WeatherHistoryStatus.FINISHED else None
    load.next_attempt_at = retry_at
    load.dispatched_at = None
    release(load)
    load.save(
        update_fields=(
            "status",
            "stop_reason",
            "finished_at",
            "next_attempt_at",
            "dispatched_at",
            "lease_token",
            "lease_expires_at",
            "failures",
        )
    )


def _delivery_failed(
    lease: DeliveryLease,
    now: Callable[[], datetime],
    reason: WeatherHistoryStop,
    *,
    error: OpenMeteoError | None = None,
) -> None:
    with _leased_load(lease, now) as locked:
        if locked is None:
            return
        load, sampled = locked
        hold = None
        if error is not None and error.status_code == 429:
            hold = WeatherHistoryHold.objects.select_for_update().get(pk=1)
            sampled = now()
            if not owns(load, lease.token, WeatherHistoryStatus.LOADING, sampled):
                return
        load.failures += 1
        retry_at = delivery_retry_at(
            sampled, load.failures, error.retry_after_seconds if error else None
        )
        if hold is not None and (hold.until is None or hold.until < retry_at):
            hold.until = retry_at
            hold.save(update_fields=("until",))
        if load.failures >= MAX_FAILURES:
            _complete(load, sampled, status=WeatherHistoryStatus.STOPPED, reason=reason)
        else:
            _complete(load, sampled, status=WeatherHistoryStatus.QUEUED, retry_at=retry_at)


def _stop(lease: DeliveryLease, now: Callable[[], datetime], reason: WeatherHistoryStop) -> None:
    with _leased_load(lease, now) as locked:
        if locked is not None:
            load, sampled = locked
            _complete(load, sampled, status=WeatherHistoryStatus.STOPPED, reason=reason)


def _refuse_access(lease: DeliveryLease, now: Callable[[], datetime]) -> None:
    with _leased_load(lease, now) as locked:
        if locked is None:
            return
        load, _ = locked
        hold = WeatherHistoryHold.objects.select_for_update().get(pk=1)
        sampled = now()
        if not owns(load, lease.token, WeatherHistoryStatus.LOADING, sampled):
            return
        hold.access_refused = True
        hold.save(update_fields=("access_refused",))
        _complete(load, sampled, status=WeatherHistoryStatus.QUEUED)


def _record_refusals(load: WeatherHistoryLoad, items: list[HistoryItem], sampled: datetime) -> None:
    for item in items:
        if item.run_time is None:
            load.set_aside.setdefault(history_item_key(item), {})["refused"] = True
        else:
            HostedRunAbsence.objects.get_or_create(
                latitude=load.latitude,
                longitude=load.longitude,
                mode=load.mode,
                model=item.model,
                kind=item.kind,
                first_hour=item.window.start,
                defaults={"recorded_at": sampled},
            )
    load.save(update_fields=("set_aside",))


def _record_series(
    lease: DeliveryLease,
    now: Callable[[], datetime],
    point: Point,
    item: HistoryItem,
    version: int,
    series: ModelSeries,
    progress: SliceProgress,
) -> bool:
    try:
        with _leased_load(lease, now) as locked:
            if locked is None:
                return False
            load, sampled = locked
            progress.succeeded = True
            if store_series(item, series, point, version=version) == "stored":
                progress.stored = True
                if progress.refused:
                    _record_refusals(load, progress.refused, sampled)
                    progress.refused.clear()
    except SeriesMismatch:
        _stop(lease, now, WeatherHistoryStop.UNREADABLE_RESPONSE)
        return False
    return True


def _deferral(item: HistoryItem, attempted_at: datetime) -> datetime | None:
    if item.run_time is None:
        return None
    cutoff = run_published_at(item.model, item.run_time) + NAMED_RUN_GRACE
    return cutoff if attempted_at < cutoff else None


def _handle_missing(
    lease: DeliveryLease,
    now: Callable[[], datetime],
    attempted_at: datetime,
    item: HistoryItem,
    progress: SliceProgress,
    *,
    empty: bool,
) -> bool:
    cutoff = _deferral(item, attempted_at)
    if cutoff is None and empty:
        _stop(lease, now, WeatherHistoryStop.PROVIDER_RUN_EMPTY)
        return False
    with _leased_load(lease, now) as locked:
        if locked is None:
            return False
        load, sampled = locked
        if cutoff is not None:
            load.set_aside.setdefault(history_item_key(item), {})["deferred_until"] = (
                cutoff.isoformat()
            )
            load.save(update_fields=("set_aside",))
        elif progress.stored:
            _record_refusals(load, [item], sampled)
        else:
            progress.refused.append(item)
    return True


def _handle_fault(
    lease: DeliveryLease,
    now: Callable[[], datetime],
    attempted_at: datetime,
    item: HistoryItem,
    progress: SliceProgress,
    error: OpenMeteoError,
) -> bool:
    empty = error.code == "provider_run_empty"
    if empty or (error.status_code == 400 and error.reason is not None):
        return _handle_missing(lease, now, attempted_at, item, progress, empty=empty)
    if error.code in ACCESS_FAILURES:
        _refuse_access(lease, now)
    elif error.retryable:
        _delivery_failed(lease, now, WeatherHistoryStop.PROVIDER_UNAVAILABLE, error=error)
    else:
        reason = (
            WeatherHistoryStop.UNREADABLE_RESPONSE
            if error.code in UNREADABLE_FAILURES
            else WeatherHistoryStop.REQUEST_REFUSED
        )
        _stop(lease, now, reason)
    return False


def _finish_slice(
    lease: DeliveryLease, now: Callable[[], datetime], progress: SliceProgress, *, more: bool
) -> None:
    if progress.outcome is DeliveryOutcome.UNCONFIRMED_REFUSALS:
        _delivery_failed(lease, now, WeatherHistoryStop.REQUEST_REFUSED)
        return
    with _leased_load(lease, now) as locked:
        if locked is not None:
            load, sampled = locked
            if progress.outcome is DeliveryOutcome.SUCCESSFUL:
                load.failures = 0
            status = WeatherHistoryStatus.QUEUED if more else WeatherHistoryStatus.FINISHED
            _complete(load, sampled, status=status)


def _run_slice(
    lease: DeliveryLease,
    access: Access,
    items: tuple[HistoryItem, ...],
    now: Callable[[], datetime],
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
    deadline: float,
) -> None:
    point = Point(float(lease.load.latitude), float(lease.load.longitude))
    calls = 0
    next_start = monotonic()
    progress = SliceProgress()
    for item in items:
        if calls >= SLICE_CALLS:
            break
        if (delay := next_start - monotonic()) > 0:
            sleep(delay)
        reservation = reserve_weather_call(
            lease.load.pk,
            lease.token,
            item,
            now=now,
            within_actor_time=lambda: monotonic() < deadline,
            delivery_outcome=progress.outcome,
        )
        if reservation == ReservationDecision.SKIP:
            continue
        if reservation in (ReservationDecision.LOST, ReservationDecision.LIMIT):
            return
        if isinstance(reservation, ReservationDecision):
            break
        started_at = now()
        if (
            monotonic() >= deadline
            or in_update_window(started_at)
            or not request_fits_lease(lease.load.lease_expires_at, started_at)
            or month_start(started_at) != month_start(reservation.started_at)
        ):
            break
        calls += 1
        response: ModelSeries | OpenMeteoError
        try:
            response = fetch_history_item(item, access, point, now=now)
        except OpenMeteoError as error:
            response = error
        next_start = monotonic() + PACE_SECONDS
        if isinstance(response, OpenMeteoError):
            if not _handle_fault(lease, now, started_at, item, progress, response):
                return
        elif not _record_series(lease, now, point, item, reservation.version, response, progress):
            return
    else:
        _finish_slice(lease, now, progress, more=False)
        return
    _finish_slice(lease, now, progress, more=True)


def deliver_weather_history(
    load_id: int,
    *,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    deadline = monotonic() + LAST_REQUEST_START.total_seconds()
    identity = LoadIdentity.for_load(load_id)
    if identity is None:
        return
    now = timezone.now
    lease = claim_unless_contended("load_weather_history", load_id, lambda: _claim(identity, now))
    if lease is None:
        return
    try:
        items = delivery_items(lease.load, lease.plant, now())
        if not items:
            _finish_slice(lease, now, SliceProgress(), more=False)
            return
        try:
            access = configured_access()
        except OpenMeteoError:
            _refuse_access(lease, now)
            return
        if access.mode != lease.load.mode:
            _refuse_access(lease, now)
            return
        _run_slice(lease, access, items, now, monotonic, sleep, deadline)
    finally:
        WeatherHistoryLoad.objects.filter(pk=load_id, fenced_token=lease.token).update(
            fenced_token=None, fenced_until=None
        )
