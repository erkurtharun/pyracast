import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from importlib import import_module, util
from threading import Barrier
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from django.db import connection as database
from django.db import connections
from django.test import override_settings
from django.urls import reverse
from django.utils.html import strip_tags

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.plan import HistoryItem, Kind
from pyracast.metering.models import EpiasCollectionJob, EpiasJobStatus, EpiasSourceKind
from pyracast.openmeteo.series import HourWindow, Model
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.kinds import METHOD_ISSUE
from pyracast.plants.capacity import Row
from pyracast.plants.models import (
    CalibrationRun,
    CalibrationStatus,
    Plant,
    PlantConfiguration,
    PlantMethodFacts,
)
from pyracast.plants.production_changes import (
    ObservationInput,
    change_production,
    import_observations,
)
from pyracast.plants.training import run_calibration
from pyracast.regions.models import Region, RegionStatus
from pyracast.trash import RETENTION, purge_expired, restore_region, trash_region
from tests.support.admin_setup import form_fields
from tests.support.concurrency import behind_open_transaction, committed_elsewhere
from tests.support.method_issues import enrol_capacity, fake_version
from tests.support.production_changes import edit
from tests.support.weather_loads import (
    ANNUAL_FLOOR,
    AS_OF,
    DAY,
    DECLARED_START,
    EVENING_MODELS,
    HOUR,
    MIDNIGHT_MODELS,
    SECOND,
    TODAY,
    ZONE,
    WeatherKey,
    WeatherScenario,
    addressed_to,
    complete_horizon,
    history_rows,
    midnight,
    request_key,
    seed_held,
    weather_answer,
)
from tests.support.weather_loads import (
    weather as weather,
)

pytestmark = pytest.mark.django_db(transaction=True)

JUNE = date(2026, 6, 1)
GATE_DAY = midnight(TODAY)
RECENT_START = TODAY - 30 * DAY
REFUSED_RUN = {"error": True, "reason": "No archived run for this initialization"}


def _quote(plant: Plant, now: datetime) -> Any:
    name = "pyracast.method_forecasts.weather_history_planning"
    assert util.find_spec(name) is not None, "Expose the database-only weather history quote."
    return import_module(name).quote_weather_history(plant, now)


def _quote_has(quote: Any, key: WeatherKey) -> bool:
    return any(
        (item.model, item.kind, item.window.start) == (key.model, key.kind, key.first_hour)
        for item in quote.keys
    )


def _member(plant: Plant) -> Member:
    return Member(Membership.objects.get(tenant_id=plant.region.tenant_id).user)


def _record_day(plant: Plant, day: date, *, quality: str = "valid") -> list[int]:
    first = datetime.combine(day, datetime.min.time(), ZONE).astimezone(UTC)
    assert plant.current_configuration_id is not None
    result = import_observations(
        _member(plant),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        configuration_id=plant.current_configuration_id,
        unit="MWh",
        observations=[
            ObservationInput(first + hour * HOUR, first + (hour + 1) * HOUR, 1, quality)
            for hour in range(24)
        ],
    )
    assert result["count"] == 24
    calibration_ids = CalibrationRun.objects.filter(
        plant=plant, status=CalibrationStatus.PENDING
    ).values_list("pk", flat=True)
    for run_id in calibration_ids:
        assert run_calibration(run_id)
    return result["ids"]


def _facts(weather: WeatherScenario, plant: Plant, first: date) -> None:
    PlantMethodFacts.objects.create(
        plant=plant,
        revision=1,
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        altitude_m=1000,
        recorded_at=weather.clock.now,
        history_from=first,
        actor=weather.admin,
        reason="Dated facts at the approved point",
    )


def _annual_plant(
    weather: WeatherScenario, *, name: str = "Annual plant", longitude: float = 35
) -> Plant:
    plant = weather.plant(name, longitude=longitude)
    weather.connect(plant)
    return plant


def _new_load(weather: WeatherScenario, plant: Plant) -> Any:
    weather.reconcile()
    return weather.loads(plant).get()


def _allowance(now: datetime) -> int:
    month = now.astimezone(UTC).date().replace(day=1)
    return (
        history_rows("WeatherHistoryAllowance")
        .filter(month=month)
        .values_list("calls", flat=True)
        .first()
        or 0
    )


@pytest.mark.parametrize(
    ("evidence", "first", "planned"),
    [
        ("annual", date(2025, 12, 10), 1984),
        ("without-overlap", date(2026, 1, 1), 1896),
        ("realtime", date(2026, 9, 11), 556),
        ("capacity", JUNE, 1168),
        ("production-start", JUNE, 1168),
        ("facts", JUNE, 1168),
        ("old-facts", ANNUAL_FLOOR, 1984),
    ],
)
def test_weather_plan_intersects_production_and_pins_the_quote(
    weather: WeatherScenario, evidence: str, first: date, planned: int
) -> None:
    plant = weather.plant(
        first=JUNE if evidence in {"capacity", "production-start"} else DECLARED_START,
        production_start=JUNE if evidence == "production-start" else DECLARED_START,
    )
    source = weather.connect(plant, settlement=evidence != "realtime")
    if evidence in {"capacity", "old-facts", "facts"}:
        _facts(weather, plant, JUNE if evidence == "facts" else DECLARED_START)
    if evidence == "capacity":
        enrol_capacity(
            plant,
            weather.admin,
            AS_OF,
            (Row(1, JUNE, 100, 130), Row(2, date(2026, 11, 1), 110, 145)),
        )
    if evidence != "realtime":
        december = EpiasCollectionJob.objects.get(
            connection=source,
            source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
            target_date=date(2025, 12, 1),
        )
        assert december.period_end_day == date(2025, 12, 31)
        if evidence == "without-overlap":
            december.delete()
            EpiasCollectionJob.objects.filter(
                connection=source,
                source_kind=EpiasSourceKind.REALTIME_GENERATION,
                target_date__year=2025,
                target_date__month=12,
            ).delete()
    quote = _quote(plant, AS_OF)
    assert (quote.first_day, quote.planned) == (first, planned)
    assert all(item.kind in {"fixed_24h", "single_run"} for item in quote.keys)
    weather.reconcile()
    weather.reconcile()
    load = weather.loads(plant).get()
    assert plant.region.approved_binding_id is None
    assert (load.first_day, load.until, load.created_at, load.planned) == (
        first,
        AS_OF.replace(second=0),
        AS_OF,
        planned,
    )
    assert (load.mode, load.region_revision, load.calls) == ("paid", plant.region.revision, 0)
    assert weather.requests == []


@pytest.mark.parametrize(
    ("hour", "minute", "second", "expected_models", "planned"),
    [
        (4, 59, 59, (), 1980),
        (5, 0, 0, (Model.ICON_GLOBAL,), 1981),
        (5, 0, 5, (Model.ICON_GLOBAL,), 1981),
        (5, 29, 59, (Model.ICON_GLOBAL,), 1981),
        (5, 30, 0, (Model.ICON_GLOBAL, Model.GFS_GLOBAL), 1982),
        (6, 29, 59, (Model.ICON_GLOBAL, Model.GFS_GLOBAL), 1982),
        (6, 30, 0, (Model.ICON_GLOBAL, Model.GFS_GLOBAL, Model.ECMWF_AIFS025_SINGLE), 1983),
        (7, 59, 59, (Model.ICON_GLOBAL, Model.GFS_GLOBAL, Model.ECMWF_AIFS025_SINGLE), 1983),
        (8, 0, 0, MIDNIGHT_MODELS, 1984),
    ],
)
def test_quote_admits_only_published_midnight_runs(
    weather: WeatherScenario,
    hour: int,
    minute: int,
    second: int,
    expected_models: tuple[Model, ...],
    planned: int,
) -> None:
    weather.clock.now = AS_OF.replace(hour=hour, minute=minute, second=second)
    plant = _annual_plant(weather)
    quote = _quote(plant, weather.clock.now)
    assert quote.planned == planned
    assert {
        model for model in MIDNIGHT_MODELS if _quote_has(quote, WeatherKey(model, GATE_DAY))
    } == set(expected_models)
    assert weather.requests == []


@pytest.mark.parametrize(
    "evidence",
    [
        "no-source",
        "eic-only",
        "fixed",
        "stale",
        "zone",
        "old-jobs",
        "unusable",
        "superseded",
        "inconsistent-capacity",
    ],
)
def test_weather_history_needs_current_approved_tracking_and_production(
    weather: WeatherScenario, evidence: str
) -> None:
    plant = weather.plant(
        mounting="fixed" if evidence == "fixed" else "tracking",
        eic="40X0000000000001" if evidence == "eic-only" else "",
        reference_days=(TODAY - DAY,) if evidence in {"unusable", "superseded"} else (),
    )
    if evidence in {"fixed", "stale", "zone", "old-jobs", "inconsistent-capacity"}:
        link = weather.connect(plant)
        if evidence == "old-jobs":
            EpiasCollectionJob.objects.filter(connection=link).update(connection_revision=2)
        elif evidence == "stale":
            Region.objects.filter(pk=plant.region_id).update(revision=2)
        elif evidence == "zone":
            Region.objects.filter(pk=plant.region_id).update(timezone="UTC")
            assert plant.current_configuration_id is not None
            PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
                timezone="UTC"
            )
        elif evidence == "inconsistent-capacity":
            enrol_capacity(plant, weather.admin, AS_OF, (Row(1, DECLARED_START - DAY, 100, 130),))
        plant.refresh_from_db()
    if evidence == "unusable":
        _record_day(plant, TODAY - DAY, quality="invalid")
    elif evidence == "superseded":
        first = datetime.combine(TODAY - DAY, datetime.min.time(), ZONE)
        identifiers = _record_day(plant, TODAY - DAY)
        assert plant.current_configuration_id is not None
        change_production(
            _member(plant),
            plant.region.tenant_id,
            plant.region_id,
            plant.pk,
            configuration_id=plant.current_configuration_id,
            unit="MWh",
            changes=[
                edit(first + hour * HOUR, revision_id=revision, quality="invalid")
                for hour, revision in enumerate(identifiers)
            ],
        )
    assert _quote(plant, AS_OF).planned == 0
    weather.reconcile()
    assert not weather.loads(plant).exists()
    assert weather.requests == []


def test_manual_days_leave_gaps_and_paid_held_runs_are_shared(weather: WeatherScenario) -> None:
    first, last = TODAY - 14 * DAY, TODAY - DAY
    plant = weather.plant(reference_days=(first, last))
    _record_day(plant, first)
    _record_day(plant, last)
    gap = WeatherKey(Model.ICON_GLOBAL, midnight(TODAY - 7 * DAY))
    quote = _quote(plant, AS_OF)
    assert quote.first_day == first
    assert quote.planned > 0
    assert not _quote_has(quote, gap)
    load = _new_load(weather, plant)
    assert (load.first_day, load.planned) == (first, quote.planned)

    second = weather.plant("Second workspace", reference_days=(first, last))
    _record_day(second, first)
    _record_day(second, last)
    named = {WeatherKey(item.model, item.window.start, item.kind) for item in quote.keys}
    seed_held(plant, named, mode="free")
    assert _quote(second, AS_OF).planned == quote.planned
    seed_held(plant, named)
    weather.reconcile()
    weather.reconcile()
    assert _quote(second, AS_OF).planned == 0
    assert not weather.loads(second).exists()


def test_weather_waits_until_the_first_current_meter_day(weather: WeatherScenario) -> None:
    plant = weather.plant()
    link = weather.connect(plant)
    jobs = EpiasCollectionJob.objects.filter(connection=link)
    jobs.filter(source_kind=EpiasSourceKind.SETTLEMENT_INJECTION).update(
        status=EpiasJobStatus.FAILED
    )
    jobs.filter(source_kind=EpiasSourceKind.REALTIME_GENERATION).update(
        status=EpiasJobStatus.SUPERSEDED
    )
    weather.reconcile()
    assert "Waiting for production data" in weather.page(plant)
    assert not weather.loads(plant).exists()
    assert _allowance(AS_OF) == 0
    jobs.filter(source_kind=EpiasSourceKind.REALTIME_GENERATION, target_date=TODAY - DAY).update(
        status=EpiasJobStatus.SUCCEEDED
    )
    load = _new_load(weather, plant)
    assert (load.first_day, load.created_at, load.calls) == (TODAY - DAY, AS_OF, 0)
    assert weather.requests == []


def test_weather_delivery_buys_recent_keys_first_and_paces_each_slice(
    weather: WeatherScenario,
) -> None:
    plant = _annual_plant(weather)
    load = _new_load(weather, plant)
    for _ in range(10):
        before = len(weather.requests)
        weather.slice(load.pk)
        assert len(weather.requests) - before == 20
    first_twenty = [request_key(request) for _, request in weather.requests[:20]]
    expected = [
        WeatherKey(model, GATE_DAY - offset * DAY + hour * HOUR)
        for offset, hour, models in (
            (0, 0, MIDNIGHT_MODELS),
            (1, 18, EVENING_MODELS),
            (1, 0, MIDNIGHT_MODELS),
            (2, 18, EVENING_MODELS),
            (2, 0, MIDNIGHT_MODELS),
            (3, 18, EVENING_MODELS),
            (3, 0, MIDNIGHT_MODELS[:2]),
        )
        for model in models
    ]
    assert first_twenty == expected
    assert [started for started, _ in weather.requests[:20]] == [
        AS_OF + index * SECOND for index in range(20)
    ]
    recent = complete_horizon(RECENT_START)
    assert len(recent) == 196
    observed = [request_key(request) for _, request in weather.requests]
    assert set(observed[:196]) == recent
    assert recent.isdisjoint(observed[196:])
    assert all(request.method == "GET" for _, request in weather.requests)
    load.refresh_from_db()
    assert (load.calls, _allowance(AS_OF)) == (200, 200)


@pytest.mark.parametrize("boundary", ["remaining-lease", "latest-start"])
def test_weather_delivery_checks_time_again_after_claim(
    weather: WeatherScenario, boundary: str
) -> None:
    load = _new_load(weather, _annual_plant(weather))

    def advance_after_claim(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        result = execute(sql, params, many, context)
        if (
            sql.startswith("UPDATE")
            and load._meta.db_table in sql
            and params
            and "loading" in params
        ):
            if boundary == "remaining-lease":
                weather.clock.now += timedelta(seconds=245)
            else:
                weather.clock.seconds += 100
        return result

    with database.execute_wrapper(advance_after_claim):
        weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.calls, load.failures) == ("queued", 0, 0)
    assert weather.requests == []


def test_weather_delivery_yields_on_the_morning_boundary(weather: WeatherScenario) -> None:
    load = _new_load(weather, _annual_plant(weather))
    weather.clock.now = AS_OF.replace(hour=5, minute=24, second=59) + DAY
    (message,) = weather.publish()
    assert tuple(message.args) == (load.pk,)
    weather.clock.now = AS_OF.replace(hour=5, minute=29, second=50) + DAY

    def slow_answer(request: httpx.Request) -> httpx.Response:
        weather.clock.advance(timedelta(seconds=10))
        return weather_answer(request)

    weather.answer = slow_answer
    weather.deliver(load.pk)
    assert len(weather.requests) <= 1
    assert all(
        started < AS_OF.replace(hour=5, minute=30, second=0) + DAY
        for started, _ in weather.requests
    )
    load.refresh_from_db()
    assert (load.status, load.failures, load.calls) == ("queued", 0, len(weather.requests))


def test_expired_weather_worker_cannot_store_or_start_again(weather: WeatherScenario) -> None:
    load = _new_load(weather, _annual_plant(weather))

    def lose_lease(request: httpx.Request) -> httpx.Response:
        weather.clock.advance(timedelta(seconds=301))
        return weather_answer(request)

    weather.answer = lose_lease
    weather.slice(load.pk)
    assert len(weather.requests) == 1
    assert not HostedRun.objects.exists()
    load.refresh_from_db()
    assert (load.calls, load.failures, _allowance(AS_OF)) == (1, 0, 1)


def _dispatch_slice(weather: WeatherScenario) -> int:
    (message,) = weather.publish()
    assert message.actor_name == "load_weather_history"
    (identifier,) = message.args
    weather.deliver(identifier)
    return int(identifier)


def _settle_caps(weather: WeatherScenario) -> None:
    for _ in range(2):
        messages = weather.publish()
        if messages:
            (message,) = messages
            weather.deliver(message.args[0])


def test_weather_per_load_limit_resumes_the_same_load_after_an_increase(
    weather: WeatherScenario,
) -> None:
    plant = _annual_plant(weather)
    weather.limits(100, 10000)
    load = _new_load(weather, plant)
    assert load.planned == 1984
    for _ in range(5):
        weather.slice(load.pk)
    _settle_caps(weather)
    load.refresh_from_db()
    assert (load.status, load.calls, _allowance(AS_OF), len(weather.requests)) == (
        "limit",
        100,
        100,
        100,
    )
    weather.clock.now = datetime(2027, 1, 1, tzinfo=UTC)
    assert weather.publish() == []
    assert _allowance(weather.clock.now) == 0
    weather.limits(2500, 10000)
    weather.slice(load.pk)
    assert weather.loads(plant).get().pk == load.pk
    assert weather.loads(plant).get().calls == 120
    assert _allowance(weather.clock.now) == 20


def test_weather_monthly_allowance_matches_every_send_and_resets_at_utc_month(
    weather: WeatherScenario,
) -> None:
    weather.limits(100, 150)
    first = _annual_plant(weather, name="First plant")
    one = _new_load(weather, first)
    second = _annual_plant(weather, name="Second plant", longitude=36)
    two = _new_load(weather, second)
    assert _allowance(AS_OF) == 0

    def check_commit(request: httpx.Request) -> httpx.Response:
        assert not database.in_atomic_block
        owner = first if addressed_to(first, request) else second
        used, calls = committed_elsewhere(
            lambda: (_allowance(AS_OF), weather.loads(owner).get().calls)
        )
        assert used == len(weather.requests)
        assert calls == sum(addressed_to(owner, sent) for _, sent in weather.requests)
        if calls == (74 if owner.pk == first.pk else 75):
            weather.clock.advance(100 * SECOND)
        return weather_answer(request)

    weather.answer = check_commit
    for _ in range(8):
        _dispatch_slice(weather)
    one.refresh_from_db()
    two.refresh_from_db()
    assert (one.calls, two.calls, _allowance(AS_OF)) == (74, 75, 149)
    _race_weather_publications(weather)
    (final,) = weather.messages()
    weather.deliver(final.args[0])
    _settle_caps(weather)
    one.refresh_from_db()
    two.refresh_from_db()
    assert one.calls + two.calls == _allowance(AS_OF) == len(weather.requests) == 150
    assert (one.status, two.status) == ("limit", "limit")
    assert history_rows("WeatherHistoryAllowance").count() == 1
    weather.clock.now = datetime(2027, 1, 1, tzinfo=UTC)
    weather.answer = weather_answer
    for _ in range(2):
        _dispatch_slice(weather)
    assert _allowance(weather.clock.now) == 40
    assert _allowance(AS_OF) == 150


def test_weather_reservation_observes_a_concurrently_lowered_limit(
    weather: WeatherScenario,
) -> None:
    weather.limits(1, 150)
    load = _new_load(weather, _annual_plant(weather))
    weather.slice(load.pk)
    weather.limits(100, 150)
    assert len(weather.publish()) == 1
    behind_open_transaction(lambda: weather.limits(1, 150), lambda: weather.deliver(load.pk))
    load.refresh_from_db()
    assert (load.status, load.calls, _allowance(AS_OF), len(weather.requests)) == ("limit", 1, 1, 1)


@pytest.mark.parametrize(
    ("kind", "first_hour", "duration"),
    [
        pytest.param("fixed_48h", midnight(date(2026, 4, 3)), DAY, id="retired-fixed-lead"),
        pytest.param("single_run", GATE_DAY - 6 * HOUR, 3 * DAY, id="unsupported-icon-cycle"),
        pytest.param("single_run", GATE_DAY, DAY, id="short-named-window"),
    ],
)
def test_weather_reservation_skips_keys_outside_the_purchase_inventory(
    weather: WeatherScenario, kind: Kind, first_hour: datetime, duration: timedelta
) -> None:
    from pyracast.method_forecasts.weather_history_reservations import (
        ReservationDecision,
        reserve_weather_call,
    )

    load = _new_load(weather, _annual_plant(weather))
    token = uuid4()
    weather.loads(load.plant).filter(pk=load.pk).update(
        status="loading", lease_token=token, lease_expires_at=AS_OF + 300 * SECOND
    )
    item = HistoryItem(
        Model.ICON_GLOBAL,
        kind,
        first_hour if kind == "single_run" else None,
        HourWindow(first_hour, first_hour + duration),
    )

    assert reserve_weather_call(load.pk, token, item, now=lambda: AS_OF) is ReservationDecision.SKIP
    load.refresh_from_db()
    assert load.calls == 0
    assert _allowance(AS_OF) == 0
    assert not history_rows("WeatherHistoryAllowance").exists()
    assert weather.requests == []


def _race_weather_publications(weather: WeatherScenario) -> None:
    rendezvous = Barrier(2, timeout=10)

    def dispatch() -> None:
        try:
            rendezvous.wait()
            weather.phase("background")
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        contenders = [pool.submit(dispatch) for _ in range(2)]
        for contender in contenders:
            contender.result(timeout=20)


def test_weather_dispatchers_share_one_first_month_reservation(weather: WeatherScenario) -> None:
    weather.limits(1, 1)
    first = _new_load(weather, _annual_plant(weather, name="First month plant"))
    other = _new_load(weather, _annual_plant(weather, name="Other month plant", longitude=36))
    _race_weather_publications(weather)
    (message,) = weather.messages()
    assert message.args[0] in {first.pk, other.pk}
    weather.deliver(message.args[0])
    _settle_caps(weather)
    assert [row.calls for row in history_rows("WeatherHistoryAllowance")] == [1]
    assert len(weather.requests) == 1


@pytest.mark.parametrize("month_state", ["first-reservation", "last-reservation"])
def test_weather_reservation_serializes_distinct_plant_leases_in_one_utc_month(
    weather: WeatherScenario, month_state: str
) -> None:
    weather.limits(100, 150)
    first = _new_load(weather, _annual_plant(weather, name="West plant"))
    second = _new_load(weather, _annual_plant(weather, name="East plant", longitude=36))
    race_last = month_state == "last-reservation"
    if race_last:
        history_rows("WeatherHistoryAllowance").create(month=AS_OF.date().replace(day=1), calls=149)
    starting = (74, 75) if race_last else (0, 0)
    leases = [(first.pk, uuid4()), (second.pk, uuid4())]
    for (identifier, token), calls in zip(leases, starting, strict=True):
        history_rows("WeatherHistoryLoad").filter(pk=identifier).update(
            status="loading",
            lease_token=token,
            lease_expires_at=AS_OF + 300 * SECOND,
            calls=calls,
            attempts=1,
        )
    name = "pyracast.method_forecasts.weather_history_reservations"
    assert util.find_spec(name) is not None, "Reserve weather spending in a database transaction."
    reserve_weather_call = import_module(name).reserve_weather_call
    item = HistoryItem(
        Model.ICON_GLOBAL, "single_run", GATE_DAY, HourWindow(GATE_DAY, GATE_DAY + 3 * DAY)
    )
    rendezvous = Barrier(2, timeout=10)

    def reserve(identifier: int, token: UUID) -> None:
        try:
            rendezvous.wait()
            reserve_weather_call(identifier, token, item, now=lambda: AS_OF)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        contenders = [pool.submit(reserve, identifier, token) for identifier, token in leases]
        for contender in contenders:
            contender.result(timeout=20)
    first.refresh_from_db()
    second.refresh_from_db()
    assert history_rows("WeatherHistoryAllowance").count() == 1
    assert first.calls + second.calls == _allowance(AS_OF) == (150 if race_last else 2)
    if race_last:
        assert (first.calls, second.calls) in {(75, 75), (74, 76)}
        assert [first.status, second.status].count("limit") == 1
    else:
        assert (first.calls, second.calls) == (1, 1)
    assert weather.requests == []


class InterruptedDeliveryError(BaseException):
    pass


def _retry(weather: WeatherScenario, plant: Plant) -> None:
    name = "pyracast.method_forecasts.weather_history_operations"
    assert util.find_spec(name) is not None, (
        "Expose the authorized weather history Retry operation."
    )
    import_module(name).retry_weather_history(
        Platform(weather.admin), plant.region.tenant_id, plant.pk, weather.clock.now
    )


@pytest.mark.parametrize("failure", ["stop", "reset", "reset-at-cap"])
def test_weather_transient_faults_retry_exactly_once_per_delivery(
    weather: WeatherScenario, failure: str
) -> None:
    load = _new_load(weather, _annual_plant(weather))
    weather.answer = lambda _: httpx.Response(503)
    for count, minutes in enumerate((1, 5, 15, 60, 60), start=1):
        started = weather.clock.now
        weather.slice(load.pk)
        load.refresh_from_db()
        assert (load.failures, load.calls) == (count, count)
        due = started + timedelta(minutes=minutes)
        assert load.next_attempt_at == due
        weather.clock.now = due - SECOND
        assert weather.publish() == []
        assert len(weather.requests) == count
        weather.clock.now = due
    if failure == "stop":
        weather.slice(load.pk)
        load.refresh_from_db()
        assert (load.status, load.stop_reason, load.calls) == ("stopped", "provider_unavailable", 6)
        assert delivery_health(weather.clock.now).alarms["weather_history_stopped"] == 1
    else:
        limited = failure == "reset-at-cap"
        if limited:
            weather.limits(6, 10000)
        weather.answer = weather_answer
        weather.slice(load.pk)
        load.refresh_from_db()
        assert (load.status, load.failures, load.calls) == (
            ("limit", 0, 6) if limited else ("queued", 0, 25)
        )
        successful_calls = load.calls
        if limited:
            weather.limits(2500, 10000)
        weather.answer = lambda _: httpx.Response(503)
        next_start = weather.clock.now
        weather.slice(load.pk)
        load.refresh_from_db()
        assert (load.failures, load.calls, load.next_attempt_at) == (
            1,
            successful_calls + 1,
            next_start + 60 * SECOND,
        )
    assert _allowance(AS_OF) == len(weather.requests) == load.calls


def test_weather_retry_after_503_delays_only_its_load(weather: WeatherScenario) -> None:
    failing = _annual_plant(weather, name="Rate limited plant")
    load = _new_load(weather, failing)
    weather.answer = lambda _: httpx.Response(503)
    weather.slice(load.pk)
    weather.clock.advance(60 * SECOND)
    weather.answer = lambda _: httpx.Response(503, headers={"Retry-After": "75"})
    started = weather.clock.now
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.failures, load.calls, load.next_attempt_at) == (2, 2, started + 75 * SECOND)
    neighbor = _new_load(weather, _annual_plant(weather, name="Other plant", longitude=36))
    weather.answer = weather_answer
    weather.slice(neighbor.pk)
    assert _allowance(AS_OF) == 22
    assert load.next_attempt_at > weather.clock.now


def test_weather_429_holds_existing_and_new_loads_until_retry_after(
    weather: WeatherScenario,
) -> None:
    first = _new_load(weather, _annual_plant(weather, name="First plant"))
    second = _new_load(weather, _annual_plant(weather, name="Existing plant", longitude=36))
    weather.answer = lambda _: httpx.Response(429, headers={"Retry-After": "120"})
    weather.slice(first.pk)
    third = _new_load(weather, _annual_plant(weather, name="Later plant", longitude=37))
    assert history_rows("WeatherHistoryHold").get().until == AS_OF + 120 * SECOND
    weather.clock.now += 119 * SECOND
    assert weather.publish() == []
    assert len(weather.requests) == _allowance(AS_OF) == 1
    assert (
        history_rows("WeatherHistoryLoad")
        .filter(pk__in=(second.pk, third.pk), failures=0, calls=0)
        .count()
        == 2
    )
    weather.clock.now += SECOND

    def shorter_limit(_: httpx.Request) -> httpx.Response:
        committed_elsewhere(
            lambda: history_rows("WeatherHistoryHold").update(until=AS_OF + 300 * SECOND)
        )
        return httpx.Response(429, headers={"Retry-After": "15"})

    weather.answer = shorter_limit
    _dispatch_slice(weather)
    assert history_rows("WeatherHistoryHold").get().until == AS_OF + 300 * SECOND
    assert _allowance(AS_OF) == 2


@pytest.mark.parametrize("status", [401, 403])
def test_weather_refused_access_holds_new_loads_until_an_authorized_retry(
    weather: WeatherScenario,
    status: int,
) -> None:
    from pyracast.metering.models import EpiasConnectionRevision, ScheduleDiscoveryJob
    from pyracast.metering.official_schedule_gate import shared_provider_pause_until
    from pyracast.method_forecasts.models import MethodSlotJob

    plant = _annual_plant(weather, name="First plant")
    first = _new_load(weather, plant)
    _new_load(weather, _annual_plant(weather, name="Existing plant", longitude=36))
    morning = MethodSlotJob.objects.create(
        plant=plant,
        slot_at=GATE_DAY - DAY + 5 * HOUR + timedelta(minutes=40),
        available_at=GATE_DAY + 2 * DAY,
        key_refused=True,
        requests_blocked_until=GATE_DAY + DAY,
    )
    revision = EpiasConnectionRevision.objects.get(connection__plant=plant)
    pause_until = AS_OF + DAY
    ScheduleDiscoveryJob.objects.update_or_create(
        connection_revision=revision,
        defaults={"available_at": pause_until, "provider_pause_until": pause_until},
    )
    weather.answer = lambda _: httpx.Response(status)
    weather.slice(first.pk)
    _new_load(weather, _annual_plant(weather, name="Later plant", longitude=37))
    assert delivery_health(AS_OF).alarms["weather_history_stopped"] == 3
    assert weather.publish() == []
    assert _allowance(AS_OF) == 1
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    action = "retry_weather_history"
    payload = form_fields(weather.client.get(url).content, action) | {"action": action}
    for _ in range(2):
        response = weather.client.post(url, payload)
        assert response.status_code == 302
        assert response.headers["Location"].endswith("#weather-history")
        assert not history_rows("WeatherHistoryHold").get().access_refused
        assert _allowance(AS_OF) == 1
    weather.limits(2, 2)
    weather.answer = weather_answer
    _dispatch_slice(weather)
    morning.refresh_from_db()
    assert morning.key_refused
    assert morning.requests_blocked_until == GATE_DAY + DAY
    assert shared_provider_pause_until(AS_OF) == pause_until
    assert _allowance(AS_OF) == len(weather.requests) == 2


@pytest.mark.parametrize(
    ("debug", "key"),
    [(True, ""), (False, ""), (True, "bad key")],
    ids=["free-mode", "paid-key-required", "invalid-key"],
)
def test_weather_local_access_failure_holds_paid_history_without_spending(
    weather: WeatherScenario, debug: bool, key: str
) -> None:
    plant = _annual_plant(weather)
    with override_settings(DEBUG=debug, PYRACAST_OPENMETEO_API_KEY=key):
        assert _quote(plant, AS_OF).planned == 1984
        load = _new_load(weather, plant)
        weather.slice(load.pk)
    load.refresh_from_db()
    assert history_rows("WeatherHistoryHold").get().access_refused
    assert (load.calls, _allowance(AS_OF)) == (0, 0)
    assert weather.requests == []
    assert not HostedRun.objects.exists()
    assert weather.publish() == []


def _morning_check(weather: WeatherScenario, plant: Plant, at: datetime) -> dict[WeatherKey, str]:
    from pyracast.method_forecasts.models import MethodCheck

    weather.clock.now = at
    weather.phase("method")
    (message,) = weather.messages(METHOD_ISSUE.queue)
    assert message.actor_name == METHOD_ISSUE.actor
    (identifier,) = message.args
    weather.actors[message.actor_name](identifier)
    check = MethodCheck.objects.get(job_id=identifier, job__plant=plant, check_at=at)
    return {
        WeatherKey(Model(run["member"]), datetime.fromisoformat(run["run"])): run["outcome"]
        for run in check.runs
        if run["outcome"] in {"held", "complete"}
    }


def _caught_up(weather: WeatherScenario) -> Plant:
    first = TODAY - 3 * DAY
    plant = weather.plant(first=first, reference_days=(TODAY,))
    weather.connect(plant)
    _facts(weather, plant, first)
    seed_held(plant, complete_horizon(first))
    fake_version(weather.monkeypatch)
    return plant


def _prepare_next_day(weather: WeatherScenario, plant: Plant) -> None:
    weather.clock.now = GATE_DAY + DAY + 5 * HOUR + timedelta(minutes=39)
    _record_day(plant, TODAY)


def test_history_and_morning_share_weather_when_history_buys_ready_runs_first(
    weather: WeatherScenario,
) -> None:
    plant = _caught_up(weather)
    after_midnight = GATE_DAY + DAY
    preceding_evening = GATE_DAY + 18 * HOUR
    aifs_evening = WeatherKey(Model.ECMWF_AIFS025_SINGLE, preceding_evening)
    ifs_evening = WeatherKey(Model.ECMWF_IFS025, preceding_evening)
    icon = WeatherKey(Model.ICON_GLOBAL, after_midnight)
    gfs = WeatherKey(Model.GFS_GLOBAL, after_midnight)
    readiness = (
        (after_midnight + timedelta(minutes=30), aifs_evening),
        (after_midnight + 2 * HOUR, ifs_evening),
    )
    for count, (published, key) in enumerate(readiness):
        weather.clock.now = published - SECOND
        weather.reconcile()
        assert weather.publish() == []
        assert _allowance(AS_OF) == count
        weather.clock.now = published
        weather.reconcile()
        assert _dispatch_slice(weather) == weather.loads(plant).latest("pk").pk
        assert request_key(weather.requests[-1][1]) == key
    weather.clock.now = after_midnight + 5 * HOUR - SECOND
    weather.reconcile()
    assert weather.publish() == []
    weather.clock.now += SECOND
    weather.reconcile()
    _dispatch_slice(weather)
    assert _allowance(AS_OF) == 3
    assert [request_key(request) for _, request in weather.requests] == [
        aifs_evening,
        ifs_evening,
        icon,
    ]
    weather.clock.now = after_midnight + 5 * HOUR + timedelta(minutes=30)
    weather.reconcile()
    assert weather.publish() == []
    _prepare_next_day(weather, plant)
    morning = after_midnight + 5 * HOUR + timedelta(minutes=40)
    outcomes = _morning_check(weather, plant, morning)
    assert [request_key(request) for _, request in weather.requests[3:]] == [gfs]
    assert all(outcomes[key] == "held" for key in (aifs_evening, ifs_evening, icon))
    assert outcomes[gfs] == "complete"
    assert _allowance(AS_OF) == 3

    aifs = WeatherKey(Model.ECMWF_AIFS025_SINGLE, after_midnight)
    ifs = WeatherKey(Model.ECMWF_IFS025, after_midnight)
    weather.clock.now = after_midnight + 6 * HOUR + timedelta(minutes=30)
    quote = _quote(plant, weather.clock.now)
    assert _quote_has(quote, aifs)
    assert not _quote_has(quote, ifs)
    weather.reconcile()
    _dispatch_slice(weather)
    weather.clock.now = after_midnight + 8 * HOUR - SECOND
    weather.reconcile()
    assert weather.publish() == []
    assert _allowance(AS_OF) == 4
    weather.clock.now += SECOND
    weather.reconcile()
    _dispatch_slice(weather)
    assert _allowance(AS_OF) == 5
    assert [request_key(request) for _, request in weather.requests] == [
        aifs_evening,
        ifs_evening,
        icon,
        gfs,
        aifs,
        ifs,
    ]


@pytest.mark.parametrize("another_plant_fills_a_gap", [False, True])
def test_history_after_the_morning_buys_only_remaining_weather_keys(
    weather: WeatherScenario, another_plant_fills_a_gap: bool
) -> None:
    plant = _caught_up(weather)
    after_midnight = GATE_DAY + DAY
    _prepare_next_day(weather, plant)
    morning = after_midnight + 5 * HOUR + timedelta(minutes=40)
    outcomes = _morning_check(weather, plant, morning)
    gate_keys = {
        WeatherKey(Model.ICON_GLOBAL, after_midnight),
        WeatherKey(Model.GFS_GLOBAL, after_midnight),
        WeatherKey(Model.ECMWF_AIFS025_SINGLE, GATE_DAY + 18 * HOUR),
        WeatherKey(Model.ECMWF_IFS025, GATE_DAY + 18 * HOUR),
    }
    assert len(weather.requests) == 4
    assert {request_key(request) for _, request in weather.requests} == gate_keys
    assert all(outcomes[key] == "complete" for key in gate_keys)
    assert _allowance(AS_OF) == 0
    weather.clock.now = after_midnight + 8 * HOUR
    load = _new_load(weather, plant)
    assert load.planned == 2
    aifs = WeatherKey(Model.ECMWF_AIFS025_SINGLE, after_midnight)
    ifs = WeatherKey(Model.ECMWF_IFS025, after_midnight)
    (message,) = weather.publish()
    assert tuple(message.args) == (load.pk,)
    if another_plant_fills_a_gap:
        neighbor = weather.plant("Plant on the same point")
        committed_elsewhere(lambda: seed_held(neighbor, {ifs}, fetched_at=weather.clock.now))
    weather.deliver(load.pk)
    load.refresh_from_db()
    history_requests = [request_key(request) for _, request in weather.requests[4:]]
    assert history_requests == ([aifs] if another_plant_fills_a_gap else [ifs, aifs])
    assert load.status == "finished"
    assert load.calls == _allowance(AS_OF) == len(history_requests)
    if not another_plant_fills_a_gap:
        plain = re.sub(r"\s+", " ", strip_tags(weather.page(plant)))
        assert "40 of 40 records ready · 2 calls in this load" in plain


def test_history_yields_when_live_production_becomes_due_during_http(
    weather: WeatherScenario,
) -> None:
    plant = _annual_plant(weather)
    load = _new_load(weather, plant)
    production = EpiasCollectionJob.objects.get(
        plant=plant, target_date=TODAY - DAY, source_kind=EpiasSourceKind.REALTIME_GENERATION
    )

    def release_live_work(request: httpx.Request) -> httpx.Response:
        updates = {
            "status": EpiasJobStatus.PENDING,
            "background": False,
            "available_at": weather.clock.now,
            "retry_until": weather.clock.now + HOUR,
        }
        committed_elsewhere(
            lambda: EpiasCollectionJob.objects.filter(pk=production.pk).update(**updates)
        )
        return weather_answer(request)

    weather.answer = release_live_work
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.failures, load.calls, len(weather.requests)) == ("queued", 0, 1, 1)


def _missing_keys(weather: WeatherScenario, keys: set[WeatherKey], *, first: date = JUNE) -> Plant:
    plant = weather.plant(first=first)
    weather.connect(plant)
    expected = complete_horizon(first, weather.clock.now.date()) - keys
    seed_held(plant, expected, fetched_at=weather.clock.now)
    return plant


@pytest.mark.parametrize("order", ["absence-first", "series-first"])
def test_a_settled_weather_400_needs_stored_data_to_establish_shared_absence(
    weather: WeatherScenario, order: str
) -> None:
    refused = WeatherKey(Model.ECMWF_IFS025, midnight(JUNE) + 18 * HOUR)
    successful_hour = midnight(JUNE + DAY) if order == "series-first" else midnight(JUNE)
    success = WeatherKey(Model.ICON_GLOBAL, successful_hour)
    plant = _missing_keys(weather, {refused, success})
    load = _new_load(weather, plant)

    def respond(request: httpx.Request) -> httpx.Response:
        if request_key(request) == refused:
            return httpx.Response(400, json=REFUSED_RUN)
        return weather_answer(request)

    weather.answer = respond
    weather.slice(load.pk)
    actual = [request_key(request) for _, request in weather.requests]
    assert actual == ([refused, success] if order == "absence-first" else [success, refused])
    absence = history_rows("HostedRunAbsence").get()
    assert (absence.mode, absence.latitude, absence.longitude) == ("paid", 39, 35)
    assert (absence.model, absence.kind, absence.first_hour) == (
        refused.model,
        refused.kind,
        refused.first_hour,
    )
    load.refresh_from_db()
    assert (load.status, load.failures, load.calls) == ("finished", 0, 2)
    assert HostedRun.objects.filter(model=success.model, first_hour=success.first_hour).exists()
    neighbor = weather.plant("Same point", first=JUNE)
    weather.connect(neighbor)
    assert _quote(neighbor, weather.clock.now).planned == 0
    elsewhere = weather.plant("Different point", first=JUNE, longitude=36)
    weather.connect(elsewhere)
    assert _quote(elsewhere, weather.clock.now).planned > 0


@pytest.mark.parametrize("cap_at", [None, 1, 6])
def test_weather_settled_only_400s_fail_once_per_slice_and_never_establish_absence(
    weather: WeatherScenario,
    cap_at: int | None,
) -> None:
    keys = {WeatherKey(model, midnight(JUNE)) for model in (Model.ICON_GLOBAL, Model.GFS_GLOBAL)}
    load = _new_load(weather, _missing_keys(weather, keys))
    weather.answer = lambda _: httpx.Response(400, json=REFUSED_RUN)
    if cap_at is not None:
        weather.limits(cap_at * 2 - 1, 10000)
    for count in range(1, 7):
        weather.slice(load.pk)
        load.refresh_from_db()
        calls = count * 2 - int(cap_at is not None and cap_at <= count)
        assert (load.failures, load.calls, len(weather.requests)) == (count, calls, calls)
        assert not load.set_aside
        assert not history_rows("HostedRunAbsence").exists()
        if cap_at == count == 1:
            assert load.status == "limit"
            assert load.next_attempt_at == weather.clock.now + 60 * SECOND
            weather.limits(2500, 10000)
            assert weather.publish() == []
        if count < 6:
            assert load.next_attempt_at > weather.clock.now
            weather.clock.now = load.next_attempt_at
    assert (load.status, load.stop_reason, _allowance(AS_OF)) == (
        "stopped",
        "request_refused",
        12 - int(cap_at is not None),
    )


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("fixed-empty", "provider_run_empty"),
        ("generic-refusal", "request_refused"),
        ("corrupt-schema", "unreadable_response"),
    ],
)
def test_weather_permanent_faults_stop_without_claiming_shared_absence(
    weather: WeatherScenario, failure: str, expected: str
) -> None:
    first = date(2026, 4, 3)
    fixed = WeatherKey(Model.ICON_GLOBAL, midnight(first), "fixed_24h")
    named = WeatherKey(Model.ICON_GLOBAL, midnight(JUNE))
    missing = fixed if failure == "fixed-empty" else named
    load = _new_load(weather, _missing_keys(weather, {missing}, first=first))

    def respond(request: httpx.Request) -> httpx.Response:
        if failure == "fixed-empty":
            return weather_answer(request, empty=True)
        if failure == "generic-refusal":
            return httpx.Response(501)
        return httpx.Response(200, json={"hourly": ["unexpected response shape"]})

    weather.answer = respond
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.stop_reason, load.calls) == ("stopped", expected, 1)
    assert [request_key(request) for _, request in weather.requests] == [missing]
    assert _allowance(AS_OF) == 1
    assert not history_rows("HostedRunAbsence").exists()


@pytest.mark.parametrize("order", ["alone", "young-first", "series-first"])
@pytest.mark.parametrize("young_answer", ["empty", "reason-bearing-400"])
def test_young_weather_is_deferred_until_its_exact_publication_age(
    weather: WeatherScenario, order: str, young_answer: str
) -> None:
    first = TODAY - 5 * DAY
    young = WeatherKey(Model.ICON_GLOBAL, GATE_DAY)
    if order == "series-first":
        weather.clock.now = GATE_DAY + DAY + timedelta(minutes=30)
        success = WeatherKey(Model.ECMWF_AIFS025_SINGLE, GATE_DAY + 18 * HOUR)
    else:
        weather.clock.now = GATE_DAY + 5 * HOUR
        success = WeatherKey(Model.ECMWF_IFS025, GATE_DAY - 6 * HOUR)
    keys = {young} if order == "alone" else {young, success}
    plant = _missing_keys(weather, keys, first=first)
    load = _new_load(weather, plant)

    def respond(request: httpx.Request) -> httpx.Response:
        if request_key(request) != young:
            return weather_answer(request)
        if young_answer == "reason-bearing-400":
            return httpx.Response(400, json=REFUSED_RUN)
        return weather_answer(request, empty=True)

    weather.answer = respond
    weather.slice(load.pk)
    expected = {
        "alone": [young],
        "young-first": [young, success],
        "series-first": [success, young],
    }
    assert [request_key(request) for _, request in weather.requests] == expected[order]
    load.refresh_from_db()
    assert (load.status, load.failures, load.calls) == ("finished", 0, len(keys))
    assert len(load.set_aside) == 1
    assert not history_rows("HostedRunAbsence").exists()
    assert "weather_history_stopped" not in delivery_health(weather.clock.now).alarms
    deadline = GATE_DAY + DAY + 5 * HOUR
    for language, copy in (
        ("en", "Next attempt: 11 Dec 2026, 05:00 UTC"),
        ("tr", "Sonraki deneme: 11 Ara 2026, 05:00 UTC"),
    ):
        plain = re.sub(r"\s+", " ", strip_tags(weather.page(plant, language)))
        assert copy in plain

    newly_ready = {WeatherKey(model, GATE_DAY + 18 * HOUR) for model in EVENING_MODELS} - keys
    seed_held(
        plant,
        newly_ready - complete_horizon(first, weather.clock.now.date()),
        fetched_at=deadline - 60 * SECOND,
    )
    next_icon = WeatherKey(Model.ICON_GLOBAL, GATE_DAY + DAY)
    if order != "series-first":
        seed_held(plant, {next_icon}, fetched_at=deadline)
    weather.clock.now = deadline - SECOND
    connections.close_all()
    weather.reconcile()
    assert weather.publish() == []
    assert weather.loads(plant).count() == 1
    assert _allowance(AS_OF) == len(keys)
    weather.clock.now = deadline
    weather.answer = lambda request: weather_answer(request, empty=True)
    weather.reconcile()
    retry = weather.loads(plant).latest("pk")
    assert retry.pk != load.pk
    weather.slice(retry.pk)
    retry.refresh_from_db()
    assert (retry.stop_reason, retry.calls, retry.status) == ("provider_run_empty", 1, "stopped")
    assert (weather.requests[-1][0], request_key(weather.requests[-1][1])) == (deadline, young)
    assert _allowance(AS_OF) == len(keys) + 1
    assert not history_rows("HostedRunAbsence").exists()
    assert delivery_health(deadline).alarms["weather_history_stopped"] == 1
    for language, reason, retry_label in (
        ("en", "The weather service returned no data", "Retry"),
        ("tr", "Hava servisi veri döndürmedi", "Yeniden dene"),
    ):
        page = weather.page(plant, language)
        assert reason in page
        assert retry_label in page
    neighbor = _new_load(weather, _annual_plant(weather, name="Unblocked neighbor", longitude=36))
    weather.answer = weather_answer
    weather.slice(neighbor.pk)
    neighbor.refresh_from_db()
    assert neighbor.calls == 20


@pytest.mark.parametrize("outcome", ["success", "timeout", "refusal", "pre-send-crash", "rollback"])
def test_partial_weather_recovery_is_reserved_at_most_once_across_deliveries(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    from pyracast.openmeteo import fetch

    first = TODAY - 10 * DAY
    partial = WeatherKey(Model.ICON_GLOBAL, GATE_DAY - 3 * DAY)
    other = WeatherKey(Model.ICON_GLOBAL, GATE_DAY - 4 * DAY)
    plant = _missing_keys(weather, {partial, other}, first=first)
    seed_held(plant, {partial}, fetched_at=partial.first_hour + 6 * HOUR, missing_daylight=True)
    load = _new_load(weather, plant)
    assert load.planned == 2

    def response(request: httpx.Request) -> httpx.Response:
        if request_key(request) == partial:
            observation = committed_elsewhere(
                lambda: (
                    _allowance(AS_OF),
                    weather.loads(plant).get().calls,
                    len(weather.loads(plant).get().set_aside),
                )
            )
            assert observation == (1, 1, 1)
            if outcome == "timeout":
                raise httpx.ReadTimeout("The recorder simulated a read timeout.", request=request)
            if outcome == "refusal":
                return httpx.Response(501)
        return weather_answer(request)

    def before_send(_: httpx.BaseTransport | None) -> httpx.Client:
        committed = committed_elsewhere(
            lambda: (
                _allowance(AS_OF),
                weather.loads(plant).get().calls,
                len(weather.loads(plant).get().set_aside),
            )
        )
        assert committed == (1, 1, 1)
        assert weather.requests == []
        raise InterruptedDeliveryError

    allowance_table = history_rows("WeatherHistoryAllowance").model._meta.db_table

    def interrupt_reservation(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        result = execute(sql, params, many, context)
        if sql.startswith("UPDATE") and allowance_table in sql:
            raise InterruptedDeliveryError
        return result

    weather.answer = response
    if outcome == "pre-send-crash":
        with monkeypatch.context() as crash:
            crash.setattr(fetch, "open_client", before_send)
            with pytest.raises(InterruptedDeliveryError):
                weather.slice(load.pk)
        weather.deliver(load.pk)
        assert weather.requests == []
    elif outcome == "rollback":
        with (
            database.execute_wrapper(interrupt_reservation),
            pytest.raises(InterruptedDeliveryError),
        ):
            weather.slice(load.pk)
        load.refresh_from_db()
        assert (load.calls, _allowance(AS_OF)) == (0, 0)
        assert not load.set_aside
        assert weather.requests == []
    else:
        weather.slice(load.pk)

    load.refresh_from_db()
    if outcome != "success":
        if outcome == "refusal":
            _retry(weather, plant)
        elif outcome == "timeout":
            weather.clock.now = load.next_attempt_at
        else:
            weather.clock.advance(301 * SECOND)
        connections.close_all()
        weather.slice(load.pk)
    load.refresh_from_db()
    sent = [request_key(request) for _, request in weather.requests]
    assert sent.count(partial) == (0 if outcome == "pre-send-crash" else 1)
    assert sent.count(other) == 1
    assert (load.status, load.calls, _allowance(AS_OF)) == ("finished", 2, 2)
    assert len(load.set_aside) == 1
    assert not history_rows("HostedRunAbsence").exists()
    versions = HostedRun.objects.filter(model=partial.model, first_hour=partial.first_hour).count()
    assert versions == (2 if outcome in {"success", "rollback"} else 1)
    weather.reconcile()
    assert weather.publish() == []
    assert weather.loads(plant).count() == 1


def test_trash_fences_weather_during_http_and_restore_replans_remaining_gaps(
    weather: WeatherScenario,
) -> None:
    ready = WeatherKey(Model.ICON_GLOBAL, GATE_DAY)
    still_missing = WeatherKey(Model.GFS_GLOBAL, GATE_DAY)
    plant = _missing_keys(weather, {ready, still_missing})
    load = _new_load(weather, plant)
    access = _member(plant)
    tenant_id, region_id = plant.region.tenant_id, plant.region_id
    weather.limits(1, 10000)
    weather.slice(load.pk)
    assert len(weather.requests) == 1
    weather.limits(2500, 10000)

    def trash_and_restore(request: httpx.Request) -> httpx.Response:
        def trash_committed() -> str:
            trash_region(access, tenant_id, region_id)
            return str(weather.loads(plant).get().status)

        assert committed_elsewhere(trash_committed) == "cancelled"
        assert (
            committed_elsewhere(lambda: restore_region(access, tenant_id, region_id).deleted_at)
            is None
        )
        weather.reconcile()
        assert weather.loads(plant).filter(status="queued").exists()
        assert weather.publish() == []
        return weather_answer(request)

    weather.answer = trash_and_restore
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.calls, _allowance(AS_OF), len(weather.requests)) == (
        "cancelled",
        2,
        2,
        2,
    )
    assert HostedRun.objects.filter(model=ready.model, first_hour=ready.first_hour).exists()
    assert not HostedRun.objects.filter(
        model=still_missing.model, first_hour=still_missing.first_hour
    ).exists()
    weather.reconcile()
    replacement = weather.loads(plant).latest("pk")
    assert (replacement.planned, replacement.calls) == (1, 0)
    assert replacement.pk != load.pk
    weather.answer = weather_answer
    weather.slice(replacement.pk)
    assert [request_key(request) for _, request in weather.requests] == [
        ready,
        still_missing,
        still_missing,
    ]


@pytest.mark.parametrize(
    "change", ["moved-cell", "new-revision", "suspended", "source-disconnected"]
)
def test_weather_rechecks_approved_identity_before_a_second_request(
    weather: WeatherScenario, change: str
) -> None:
    from pyracast.metering.operations import disconnect_epias
    from pyracast.regions.operations import correct_location

    plant = _annual_plant(weather)
    load = _new_load(weather, plant)

    def invalidate(request: httpx.Request) -> httpx.Response:
        def update_scope() -> None:
            if change == "source-disconnected":
                assert disconnect_epias(plant.pk, actor=weather.admin)
            elif change == "suspended":
                Region.objects.filter(pk=plant.region_id).update(status=RegionStatus.SUSPENDED)
            else:
                longitude = 36 if change == "moved-cell" else 35.001
                correct_location(
                    Platform(weather.admin),
                    plant.region_id,
                    expected_revision=plant.region.revision,
                    latitude=39,
                    longitude=longitude,
                    reason="Correct the recorded location",
                )

        committed_elsewhere(update_scope)
        return weather_answer(request)

    weather.answer = invalidate
    weather.slice(load.pk)
    weather.reconcile()
    load.refresh_from_db()
    assert (load.status, load.calls, _allowance(AS_OF), len(weather.requests)) == (
        "cancelled",
        1,
        1,
        1,
    )


def test_pinned_weather_continues_after_the_horizon_and_purge_preserves_shared_evidence(
    weather: WeatherScenario,
) -> None:
    key = WeatherKey(Model.ICON_GLOBAL, GATE_DAY)
    plant = _missing_keys(weather, {key})
    load = _new_load(weather, plant)
    weather.clock.advance(2 * HOUR)
    weather.reconcile()
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.until, load.calls) == ("finished", AS_OF.replace(second=0), 1)
    keeper = weather.plant("Other tenant on the same cell", first=JUNE)
    weather.connect(keeper)
    absent = history_rows("HostedRunAbsence").create(
        latitude=39,
        longitude=35,
        mode="paid",
        model=Model.GFS_GLOBAL,
        kind="single_run",
        first_hour=GATE_DAY,
        recorded_at=weather.clock.now,
    )
    assert _quote(keeper, weather.clock.now).planned == 0
    tenant_id, region_id = plant.region.tenant_id, plant.region_id
    trash_region(_member(plant), tenant_id, region_id)
    weather.clock.advance(RETENTION + SECOND)
    for _ in range(5):
        purge_expired(weather.clock.now)
        if not Plant.objects.filter(pk=plant.pk).exists():
            break
    assert not Plant.objects.filter(pk=plant.pk).exists()
    assert not weather.loads(plant).exists()
    assert Plant.objects.active().filter(pk=keeper.pk).exists()
    assert HostedRun.objects.filter(
        model=key.model, first_hour=key.first_hour, mode="paid"
    ).exists()
    assert history_rows("HostedRunAbsence").filter(pk=absent.pk).exists()
    assert _allowance(AS_OF) == 1
