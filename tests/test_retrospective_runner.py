from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Barrier
from typing import TYPE_CHECKING
from unittest.mock import MagicMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.conf import LazySettings, settings
from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, connections
from django.utils import timezone
from dramatiq import Message, Worker
from dramatiq.brokers.rabbitmq import RabbitmqBroker
from dramatiq.brokers.stub import StubBroker

from pyracast.db import violated_constraint
from pyracast.forecasts.models import CollectionJob, CollectionSchedule, DispatcherStatus
from pyracast.metering.models import EpiasCollectionJob
from pyracast.method_forecasts import retrospective_runtime
from pyracast.method_forecasts.models import RetrospectiveUnit
from pyracast.method_forecasts.retrospective import start_retrospective
from pyracast.method_forecasts.scheduler import dispatch_method_issues
from pyracast.orchestration import dispatcher
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.kinds import KINDS, QUEUES, WORKER_QUEUES, register_actors
from pyracast.plants.models import CalibrationRun, MethodIssue, MountingType, PlantConfiguration
from pyracast.trash import trash_region
from tests.support.concurrency import committed_elsewhere, paused_in
from tests.support.domain import System
from tests.support.metering import connect
from tests.support.method_issues import enroll, fake_version, pending_slot, recorded_access
from tests.support.rabbitmq import install_fake_rabbitmq
from tests.support.retrospective import (
    DAY,
    NOW,
    SLOT,
    TIMES,
    held_issue,
    held_run,
    retrospective_plant,
)
from tests.support.trash_operations import sibling, sibling_plant

if TYPE_CHECKING:
    from pytest_django.fixtures import DjangoAssertNumQueries

    from pyracast.method_forecasts.models import RetrospectiveRequest
    from pyracast.plants.models import Plant, PlantMethodFacts

pytestmark = pytest.mark.django_db(transaction=True)
STEP = timedelta(seconds=30)
ISTANBUL = ZoneInfo("Europe/Istanbul")


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant, PlantMethodFacts]:
    system, plant, facts = retrospective_plant(monkeypatch)
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    return system, plant, facts


def request_days(
    system: System,
    facts: PlantMethodFacts,
    *,
    first: date = DAY,
    times: tuple[str, ...] = TIMES[1:],
    now: datetime = NOW,
) -> RetrospectiveRequest:
    return start_retrospective(
        system.admin, facts.plant.region_id, first, DAY, times, expected_facts=facts.pk, now=now
    )


def local_clock(value: str, zone: ZoneInfo = ISTANBUL) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=zone).astimezone(UTC)


def queued(broker: StubBroker, name: str) -> list[int]:
    return [int(Message.decode(payload).args[0]) for payload in broker.queues[name].queue]


def test_the_past_day_actor_shares_the_leased_worker_deadline() -> None:
    from pyracast.background.deadlines import ACTORS, DISPATCH_RESERVATION, LEASE, ActorBound
    from pyracast.orchestration.kinds import RETROSPECTIVE_UNIT

    actor = register_actors(StubBroker())[RETROSPECTIVE_UNIT.actor]
    assert (actor.actor_name, actor.queue_name) == ("compute_retrospective_unit", "retrospective")
    assert actor.options["max_retries"] == 0
    assert actor.options["time_limit"] == 210_000
    assert QUEUES[-2:] == ("method", "retrospective")
    assert ACTORS[actor.actor_name] == ActorBound(LEASE, timedelta(seconds=210))
    assert (
        max(ACTORS[kind.actor].longest_run for kind in KINDS if kind.queue in WORKER_QUEUES)
        <= DISPATCH_RESERVATION
    )


def test_dispatch_reserves_the_latest_slot_and_resends_it_when_the_reservation_expires(
    monkeypatch: pytest.MonkeyPatch, site: tuple[System, Plant, PlantMethodFacts]
) -> None:
    from pyracast.background.deadlines import DISPATCH_RESERVATION
    from pyracast.method_forecasts.retrospective_runtime import dispatch_retrospective

    system, _, facts = site
    request = request_days(system, facts, first=DAY - timedelta(days=1), times=TIMES)
    unit = request.units.get(slot_at=SLOT)
    actor = MagicMock()

    def committed_reservation(unit_id: int) -> None:
        reservation = committed_elsewhere(lambda: request.units.get(pk=unit_id).dispatched_at)
        assert reservation == timezone.now()

    actor.send.side_effect = committed_reservation
    assert dispatch_retrospective(actor) == 1
    actor.send.assert_called_once_with(unit.pk)
    unit.refresh_from_db()
    assert unit.dispatched_at == NOW

    monkeypatch.setattr(timezone, "now", lambda: NOW + STEP)
    assert dispatch_retrospective(actor) == 0
    actor.send.assert_called_once_with(unit.pk)

    monkeypatch.setattr(timezone, "now", lambda: NOW + DISPATCH_RESERVATION)
    assert dispatch_retrospective(actor) == 1
    assert [call.args for call in actor.send.call_args_list] == [(unit.pk,), (unit.pk,)]


@pytest.mark.parametrize(
    ("status", "block"),
    [
        ("pending", True),
        ("held", True),
        ("expired", True),
        ("retry_due", True),
        ("retry_later", False),
        ("trashed", False),
        ("disabled", False),
    ],
)
def test_the_phase_yields_to_due_or_running_live_forecasts(
    site: tuple[System, Plant, PlantMethodFacts], status: str, block: bool
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import dispatch_retrospective

    system, plant, facts = site
    unit = request_days(system, facts).units.get()
    job_plant = sibling_plant(system) if status in {"trashed", "disabled"} else plant
    job = pending_slot(job_plant, NOW)
    if status in {"held", "expired"}:
        job.status = "running"
        job.lease_token = uuid4()
        job.lease_expires_at = NOW + STEP if status == "held" else NOW
        job.save(update_fields=("status", "lease_token", "lease_expires_at"))
    elif status in {"retry_due", "retry_later"}:
        job.status = "retry"
        job.available_at = NOW + STEP if status == "retry_later" else NOW
        job.save(update_fields=("status", "available_at"))
    elif status == "trashed":
        trash_region(system.member, system.tenant.pk, job_plant.region_id)
    elif status == "disabled":
        CollectionSchedule.objects.create(
            region_id=job_plant.region_id, enabled=False, effective_from=NOW
        )
    actor = MagicMock()

    assert dispatch_retrospective(actor) == int(not block)
    assert [call.args for call in actor.send.call_args_list] == ([] if block else [(unit.pk,)])


def test_a_due_method_slot_keeps_priority_while_its_collection_is_waiting(
    site: tuple[System, Plant, PlantMethodFacts],
) -> None:
    system, plant, facts = site
    request_days(system, facts)
    job = pending_slot(plant, NOW)
    binding_id = plant.region.approved_binding_id
    assert binding_id is not None
    CollectionJob.objects.create(
        binding_id=binding_id,
        endpoint="forecasts",
        scheduled_for=job.slot_at,
        available_at=NOW + STEP,
        target_date=job.slot_at.date(),
        status="pending",
    )
    actor = MagicMock()

    assert retrospective_runtime.dispatch_retrospective(actor) == 0
    actor.send.assert_not_called()


@pytest.mark.parametrize(("endpoint", "block"), [("forecasts", True), ("estimated_actuals", False)])
def test_only_live_forecast_collection_blocks_past_day_work(
    site: tuple[System, Plant, PlantMethodFacts], endpoint: str, block: bool
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import dispatch_retrospective

    system, _, facts = site
    unit = request_days(system, facts).units.get()
    CollectionJob.objects.create(
        binding=system.binding,
        endpoint=endpoint,
        scheduled_for=NOW,
        available_at=NOW,
        target_date=NOW.date(),
    )
    actor = MagicMock()

    assert dispatch_retrospective(actor) == int(not block)
    assert [call.args for call in actor.send.call_args_list] == ([] if block else [(unit.pk,)])


@pytest.mark.parametrize(
    ("state", "blocks"), [("due", True), ("future", False), ("expired", False)]
)
def test_the_phase_yields_to_metering_that_can_be_published_now(
    site: tuple[System, Plant, PlantMethodFacts], state: str, blocks: bool
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import dispatch_retrospective

    system, plant, facts = site
    unit = request_days(system, facts).units.get()
    meter = connect(plant, system.admin)
    jobs = EpiasCollectionJob.objects.filter(connection=meter)
    job = jobs.order_by("pk").first()
    assert job is not None
    jobs.exclude(pk=job.pk).update(status="succeeded")
    jobs.filter(pk=job.pk).update(
        available_at=NOW + STEP if state == "future" else NOW,
        retry_until=NOW if state == "expired" else None,
    )
    actor = MagicMock()

    assert dispatch_retrospective(actor) == int(not blocks)
    assert [call.args for call in actor.send.call_args_list] == ([] if blocks else [(unit.pk,)])
    job.refresh_from_db()
    assert job.status == "pending"


@pytest.mark.parametrize(
    ("status", "block"), [("pending", True), ("running", True), ("ready", False)]
)
def test_the_phase_yields_to_calibration_that_can_use_the_worker(
    site: tuple[System, Plant, PlantMethodFacts], status: str, block: bool
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import dispatch_retrospective

    system, plant, facts = site
    unit = request_days(system, facts).units.get()
    configuration = plant.current_configuration
    assert configuration is not None
    CalibrationRun.objects.create(
        plant=plant,
        configuration=configuration,
        binding=system.binding,
        requested_by=system.member,
        window_start=DAY,
        window_end=DAY,
        cutoff_at=NOW,
        status=status,
        completed_at=NOW if status == "ready" else None,
        lease_token=uuid4() if status == "running" else None,
        lease_expires_at=NOW + STEP if status == "running" else None,
    )
    actor = MagicMock()

    assert dispatch_retrospective(actor) == int(not block)
    assert [call.args for call in actor.send.call_args_list] == ([] if block else [(unit.pk,)])


@pytest.mark.parametrize("held", [True, False])
def test_only_a_held_past_day_lease_prevents_another_unit_from_being_sent(
    site: tuple[System, Plant, PlantMethodFacts], held: bool
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import dispatch_retrospective

    system, _, facts = site
    request = request_days(system, facts, times=TIMES)
    earlier, later = request.units.order_by("slot_at")
    request.units.filter(pk=earlier.pk).update(
        status="running", lease_token=uuid4(), lease_expires_at=NOW + STEP if held else NOW
    )
    actor = MagicMock()

    assert dispatch_retrospective(actor) == int(not held)
    assert [call.args for call in actor.send.call_args_list] == ([] if held else [(later.pk,)])


@pytest.mark.parametrize(
    ("clock", "publishes"),
    [
        ("08:39:59", True),
        ("08:40:00", False),
        ("09:15:00", False),
        ("10:35:00", False),
        ("10:35:01", True),
    ],
)
def test_the_phase_skips_both_inclusive_update_windows(
    monkeypatch: pytest.MonkeyPatch,
    site: tuple[System, Plant, PlantMethodFacts],
    clock: str,
    publishes: bool,
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import dispatch_retrospective

    system, _, facts = site
    unit = request_days(system, facts).units.get()
    monkeypatch.setattr(timezone, "now", lambda: local_clock(f"2026-12-02T{clock}"))
    actor = MagicMock()

    assert dispatch_retrospective(actor) == int(publishes)
    assert [call.args for call in actor.send.call_args_list] == ([(unit.pk,)] if publishes else [])


@pytest.mark.parametrize("schedule", ["default", "disabled", "trashed", "unapproved"])
def test_only_active_approved_regions_with_enabled_updates_protect_their_times(
    monkeypatch: pytest.MonkeyPatch,
    site: tuple[System, Plant, PlantMethodFacts],
    schedule: str,
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import dispatch_retrospective

    system, _, facts = site
    unit = request_days(system, facts).units.get()
    region, _ = sibling(system)
    cutoff = settings.PYRACAST_CUTOFF_LOCAL.strftime("%H:%M")
    if schedule != "default":
        CollectionSchedule.objects.create(
            region=region, times=[cutoff], enabled=schedule != "disabled", effective_from=NOW
        )
    if schedule == "trashed":
        trash_region(system.member, system.tenant.pk, region.pk)
    if schedule == "unapproved":
        type(region).objects.filter(pk=region.pk).update(status="pending", approved_binding=None)
    monkeypatch.setattr(timezone, "now", lambda: local_clock(f"2026-12-02T{cutoff}"))
    actor = MagicMock()

    publishes = schedule != "default"
    assert dispatch_retrospective(actor) == int(publishes)
    assert [call.args for call in actor.send.call_args_list] == ([(unit.pk,)] if publishes else [])


def test_the_next_local_day_can_protect_the_last_minutes_of_today(
    monkeypatch: pytest.MonkeyPatch, site: tuple[System, Plant, PlantMethodFacts]
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import dispatch_retrospective

    system, _, facts = site
    request_days(system, facts)
    CollectionSchedule.objects.filter(region=system.region).update(times=["00:05"])
    monkeypatch.setattr(timezone, "now", lambda: local_clock("2026-12-01T23:55:00"))
    actor = MagicMock()

    assert dispatch_retrospective(actor) == 0
    actor.send.assert_not_called()


def test_update_windows_use_each_regions_zone_and_skip_nonexistent_times(
    site: tuple[System, Plant, PlantMethodFacts],
) -> None:
    from pyracast.method_forecasts.retrospective_throttle import in_update_window, update_times

    system, _, _ = site
    region, _ = sibling(system)
    berlin = ZoneInfo("Europe/Berlin")
    type(region).objects.filter(pk=region.pk).update(timezone=berlin.key)
    CollectionSchedule.objects.create(region=region, times=["02:30"], effective_from=NOW)
    valid = local_clock("2026-03-28T02:30", berlin)
    nonexistent = local_clock("2026-03-29T02:30", berlin)

    assert in_update_window(valid)
    assert valid in update_times(nonexistent)
    assert nonexistent not in update_times(nonexistent)
    assert not in_update_window(nonexistent)


@pytest.mark.parametrize(
    "first_state", ["pending", "trashed", "unapproved", "future", "expired", "all_future"]
)
def test_the_oldest_request_with_eligible_work_goes_first(
    monkeypatch: pytest.MonkeyPatch,
    site: tuple[System, Plant, PlantMethodFacts],
    first_state: str,
) -> None:
    system, _, facts = site
    other = sibling_plant(system)
    binding_id = other.region.approved_binding_id
    configuration_id = other.current_configuration_id
    assert binding_id is not None
    assert configuration_id is not None
    CollectionJob.objects.create(
        binding_id=binding_id,
        target_date=NOW.date(),
        scheduled_for=NOW - timedelta(days=1),
        available_at=NOW - timedelta(days=1),
        status="succeeded",
    )
    PlantConfiguration.objects.filter(pk=configuration_id).update(
        mounting_type=MountingType.TRACKING
    )
    other.refresh_from_db()
    other_facts = enroll(system, other, monkeypatch, at=NOW)
    CollectionSchedule.objects.create(
        region_id=other.region_id, times=list(TIMES), effective_from=NOW
    )
    newer = request_days(system, other_facts, now=NOW + STEP).units.get()
    older = request_days(system, facts).units.get()
    if first_state == "trashed":
        trash_region(system.member, system.tenant.pk, system.region.pk)
    if first_state == "unapproved":
        type(system.region).objects.filter(pk=system.region.pk).update(
            status="pending", approved_binding=None
        )
    if first_state in {"future", "all_future"}:
        RetrospectiveUnit.objects.filter(pk=older.pk).update(
            status="retry", available_at=NOW + 3 * STEP
        )
    if first_state == "all_future":
        RetrospectiveUnit.objects.filter(pk=newer.pk).update(available_at=NOW + 3 * STEP)
    if first_state == "expired":
        RetrospectiveUnit.objects.filter(pk=older.pk).update(
            status="running", available_at=NOW + 3 * STEP, lease_token=uuid4(), lease_expires_at=NOW
        )
    monkeypatch.setattr(timezone, "now", lambda: NOW + 2 * STEP)
    actor = MagicMock()

    from pyracast.method_forecasts.retrospective_runtime import dispatch_retrospective

    if first_state == "all_future":
        assert dispatch_retrospective(actor) == 0
        actor.send.assert_not_called()
    else:
        assert dispatch_retrospective(actor) == 1
        actor.send.assert_called_once_with(
            newer.pk if first_state in {"trashed", "unapproved", "future"} else older.pk
        )


def test_overlapping_dispatchers_publish_and_reserve_only_one_unit(
    site: tuple[System, Plant, PlantMethodFacts],
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import dispatch_retrospective

    system, _, facts = site
    request = request_days(system, facts, times=TIMES)
    broker = StubBroker()
    actor = register_actors(broker)["compute_retrospective_unit"]
    together = Barrier(2, timeout=10)

    def dispatch() -> int:
        try:
            connection.ensure_connection()
            together.wait()
            return dispatch_retrospective(actor)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.submit(dispatch), pool.submit(dispatch)
        assert sorted((first.result(timeout=20), second.result(timeout=20))) == [0, 1]

    unit = request.units.get(slot_at=SLOT)
    assert queued(broker, actor.queue_name) == [unit.pk]
    assert list(request.units.exclude(dispatched_at=None).values_list("pk", "dispatched_at")) == [
        (unit.pk, NOW)
    ]


def test_dispatch_waits_for_the_head_claim_and_reserves_nothing(
    monkeypatch: pytest.MonkeyPatch, site: tuple[System, Plant, PlantMethodFacts]
) -> None:
    from pyracast.background.deadlines import DISPATCH_RESERVATION

    system, plant, facts = site
    request = request_days(system, facts, times=TIMES)
    earlier, head = request.units.order_by("slot_at")
    first_actor = MagicMock()
    assert retrospective_runtime.dispatch_retrospective(first_actor) == 1
    first_actor.send.assert_called_once_with(head.pk)
    monkeypatch.setattr(timezone, "now", lambda: NOW + DISPATCH_RESERVATION + STEP)
    scope = retrospective_runtime.UnitScope(
        head.pk, request.pk, plant.pk, system.region.pk, system.tenant.pk
    )
    actor = MagicMock()

    lease, published = paused_in(
        monkeypatch,
        retrospective_runtime,
        "take",
        holder=lambda: retrospective_runtime._claim(scope),
        other=lambda: retrospective_runtime.dispatch_retrospective(actor),
        after=True,
        require_blocking=True,
    )

    assert lease is not None
    assert published == 0
    actor.send.assert_not_called()
    earlier.refresh_from_db()
    assert earlier.dispatched_at is None
    assert list(request.units.filter(status="running").values_list("pk", "lease_token")) == [
        (head.pk, lease.token)
    ]


@pytest.mark.parametrize("blocker", ["live_job", "window"])
def test_the_worker_yields_at_claim_without_spending_an_attempt(
    monkeypatch: pytest.MonkeyPatch, site: tuple[System, Plant, PlantMethodFacts], blocker: str
) -> None:
    system, plant, facts = site
    request = request_days(system, facts)
    unit = request.units.get()
    if blocker == "live_job":
        pending_slot(plant, NOW)
    else:
        monkeypatch.setattr(timezone, "now", lambda: local_clock("2026-12-02T09:50:00"))
    scope = retrospective_runtime.UnitScope(
        unit.pk, request.pk, plant.pk, system.region.pk, system.tenant.pk
    )

    assert retrospective_runtime._claim(scope) is None
    unit.refresh_from_db()
    assert (unit.status, unit.attempts, unit.lease_token, unit.lease_expires_at) == (
        "pending",
        0,
        None,
        None,
    )
    assert unit.dispatched_at is None
    assert not MethodIssue.objects.filter(plant=plant).exists()


@pytest.mark.parametrize("live_arrives", [True, False])
def test_claim_releases_the_reservation_whether_it_yields_or_takes_a_lease(
    site: tuple[System, Plant, PlantMethodFacts], live_arrives: bool
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import dispatch_retrospective

    system, plant, facts = site
    request = request_days(system, facts)
    unit = request.units.get()
    assert dispatch_retrospective(MagicMock()) == 1
    if live_arrives:
        pending_slot(plant, NOW)
    scope = retrospective_runtime.UnitScope(
        unit.pk, request.pk, plant.pk, system.region.pk, system.tenant.pk
    )
    lease = retrospective_runtime._claim(scope)

    unit.refresh_from_db()
    assert unit.dispatched_at is None
    if live_arrives:
        assert lease is None
        assert (unit.status, unit.attempts, unit.lease_token) == ("pending", 0, None)
    else:
        assert lease is not None
        assert (unit.status, unit.attempts, unit.lease_token) == ("running", 1, lease.token)
        assert unit.lease_expires_at is not None
        assert unit.lease_expires_at > NOW


@pytest.mark.parametrize(
    ("outcome", "reason"), [("not_computed", "attempts_exhausted"), ("already_there", "")]
)
def test_claim_clears_the_reservation_when_it_finishes_without_a_lease(
    site: tuple[System, Plant, PlantMethodFacts], outcome: str, reason: str
) -> None:
    system, plant, facts = site
    request = request_days(system, facts)
    unit = request.units.get()
    if reason == "attempts_exhausted":
        request.units.update(
            status="running", attempts=3, lease_token=uuid4(), lease_expires_at=NOW
        )
    else:
        held_issue(facts, slot=unit.slot_at, day=unit.target_date)
    assert retrospective_runtime.dispatch_retrospective(MagicMock()) == 1
    assert request.units.get().dispatched_at == NOW
    scope = retrospective_runtime.UnitScope(
        unit.pk, request.pk, plant.pk, system.region.pk, system.tenant.pk
    )

    assert retrospective_runtime._claim(scope) is None

    unit.refresh_from_db()
    assert (unit.status, unit.outcome, unit.reason, unit.finished_at) == (
        "done",
        outcome,
        reason,
        NOW,
    )
    assert (unit.dispatched_at, unit.lease_token, unit.lease_expires_at) == (None, None, None)


def test_postgresql_refuses_a_reservation_on_a_completed_unit(
    site: tuple[System, Plant, PlantMethodFacts],
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import dispatch_retrospective

    system, _, facts = site
    unit = request_days(system, facts).units.get()
    assert dispatch_retrospective(MagicMock()) == 1

    with pytest.raises(IntegrityError) as error, connection.cursor() as cursor:
        cursor.execute(
            "UPDATE method_forecasts_retrospectiveunit SET status = 'done', "
            "outcome = 'already_there', finished_at = %s WHERE id = %s",
            [NOW, unit.pk],
        )
    assert violated_constraint(error.value) == "retrospectiveunit_dispatch_chk"


def test_a_past_day_phase_failure_leaves_the_live_phase_healthy(
    monkeypatch: pytest.MonkeyPatch, site: tuple[System, Plant, PlantMethodFacts]
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import dispatch_retrospective

    _, plant, _ = site
    job = pending_slot(plant, NOW)
    broker = StubBroker()
    monkeypatch.setattr(dispatcher, "make_broker", lambda: broker)
    monkeypatch.setattr(
        dispatcher, dispatch_retrospective.__name__, MagicMock(side_effect=RuntimeError)
    )

    with pytest.raises(CommandError, match=r"Failed dispatch phase\(s\): retrospective$"):
        call_command("dispatch")

    assert queued(broker, "method") == [job.pk]
    assert list(
        DispatcherStatus.objects.exclude(last_error="").values_list("phase", "last_error")
    ) == [("retrospective", "RuntimeError")]
    assert delivery_health(NOW).unhealthy_phases == ["retrospective"]


def test_live_forecasts_still_publish_while_a_past_day_unit_is_running(
    site: tuple[System, Plant, PlantMethodFacts],
) -> None:
    system, plant, facts = site
    request = request_days(system, facts)
    request.units.update(status="running", lease_token=uuid4(), lease_expires_at=NOW + STEP)
    job = pending_slot(plant, NOW)
    broker = StubBroker()
    actor = register_actors(broker)["issue_method_forecast"]

    assert dispatch_method_issues(actor).published == 1
    assert queued(broker, "method") == [job.pk]


def test_past_day_dispatch_does_not_ask_the_broker_for_queue_counts(
    monkeypatch: pytest.MonkeyPatch, site: tuple[System, Plant, PlantMethodFacts]
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import dispatch_retrospective

    system, _, facts = site
    unit = request_days(system, facts).units.get()
    rabbitmq = install_fake_rabbitmq(monkeypatch)
    broker = RabbitmqBroker(url="amqp://broker.invalid/", confirm_delivery=True)
    actor = register_actors(broker)["compute_retrospective_unit"]
    counts = MagicMock(side_effect=RuntimeError("Queue counts are unavailable"))
    monkeypatch.setattr(broker, "get_queue_message_counts", counts)

    try:
        assert dispatch_retrospective(actor) == 1
        messages = rabbitmq.queues[actor.queue_name]
        assert [Message.decode(payload).args for payload in messages] == [(unit.pk,)]
        counts.assert_not_called()
    finally:
        broker.close()


def test_the_shared_worker_computes_the_reserved_unit_before_the_next_is_sent(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    site: tuple[System, Plant, PlantMethodFacts],
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import dispatch_retrospective

    system, _, facts = site
    request = request_days(system, facts, times=TIMES)
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    midnight = SLOT.replace(hour=0, minute=0)
    for offset in (-1, 0, 1):
        held_run(midnight + timedelta(days=offset), fetched_at=NOW)
    earlier, later = request.units.order_by("slot_at")
    broker = StubBroker()
    actor = register_actors(broker)["compute_retrospective_unit"]
    assert dispatch_retrospective(actor) == 1
    assert queued(broker, actor.queue_name) == [later.pk]

    worker = Worker(broker, queues=set(WORKER_QUEUES), worker_threads=1)
    worker.start()
    try:
        broker.join(actor.queue_name, timeout=10000, fail_fast=True)
        worker.join()
    finally:
        worker.stop()

    later.refresh_from_db()
    assert (later.status, later.outcome, later.dispatched_at, later.attempts) == (
        "done",
        "computed",
        None,
        1,
    )
    assert dispatch_retrospective(actor) == 1
    assert queued(broker, actor.queue_name) == [earlier.pk]


def test_the_phase_without_open_requests_uses_at_most_two_queries(
    django_assert_max_num_queries: DjangoAssertNumQueries,
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import dispatch_retrospective

    actor = MagicMock()
    with django_assert_max_num_queries(2, info="Publishing without open requests"):
        assert dispatch_retrospective(actor) == 0
    actor.send.assert_not_called()
