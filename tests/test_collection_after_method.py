from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.forecasts import runtime
from pyracast.forecasts.jobs.ready import pending_job_ids
from pyracast.forecasts.models import CollectionJob, CollectionSchedule
from pyracast.forecasts.scheduler import enqueue_due
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.orchestration import dispatcher
from pyracast.orchestration.kinds import COLLECTION, METHOD_ISSUE, register_actors
from pyracast.plants.models import Plant
from pyracast.trash import trash_region
from tests.support.domain import NOW, System
from tests.support.method_issues import SLOT, enroll, pending_slot
from tests.support.plant_operations import make_plant
from tests.support.trash_operations import sibling

pytestmark = pytest.mark.django_db(transaction=True)

AFTER_SLOT = SLOT + timedelta(seconds=5)


@pytest.fixture
def scheduled_plant(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant, CollectionSchedule]:
    system, plant = make_plant(monkeypatch)
    schedule = CollectionSchedule.objects.create(
        region=system.region, times=["08:50", "09:50"], effective_from=NOW
    )
    return system, plant, schedule


def collection_messages(broker: StubBroker) -> set[int]:
    queue = broker.queues[COLLECTION.queue]
    return {int(Message.decode(queue.get_nowait()).args[0]) for _ in range(queue.qsize())}


@pytest.mark.parametrize(
    ("status", "lease_minutes"),
    [("succeeded", None), ("failed", None), ("retry", None), ("stale", None), ("running", -1)],
    ids=["succeeded", "failed", "retry", "stale", "expired"],
)
def test_collection_waits_only_while_the_same_slot_method_job_is_pending_or_leased(
    scheduled_plant: tuple[System, Plant, CollectionSchedule],
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    lease_minutes: int | None,
) -> None:
    system, plant, _ = scheduled_plant
    enroll(system, plant, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: AFTER_SLOT)
    monkeypatch.setattr(runtime, "datetime", SimpleNamespace(now=lambda _: AFTER_SLOT))
    broker = StubBroker()
    actors = register_actors(broker)
    phases = dict(dispatcher.phases(actors))
    for operation in phases.values():
        operation()
    provider_jobs = CollectionJob.objects.filter(binding=system.binding, scheduled_for=SLOT)
    assert set(provider_jobs.values_list("endpoint", flat=True)) == {
        "forecasts",
        "estimated_actuals",
    }
    provider_ids = set(provider_jobs.values_list("pk", flat=True))
    assert collection_messages(broker).isdisjoint(provider_ids)
    job = MethodSlotJob.objects.get(plant=plant, slot_at=SLOT)
    assert Message.decode(broker.queues[METHOD_ISSUE.queue].get_nowait()).args == (job.pk,)

    phases["collection"]()
    assert collection_messages(broker).isdisjoint(provider_ids)
    job.status = "running"
    job.lease_token = uuid4()
    job.lease_expires_at = AFTER_SLOT + timedelta(minutes=5)
    job.save(update_fields=("status", "lease_token", "lease_expires_at"))
    phases["collection"]()
    assert collection_messages(broker).isdisjoint(provider_ids)

    job.status = status
    job.lease_token = None if lease_minutes is None else uuid4()
    job.lease_expires_at = (
        None if lease_minutes is None else AFTER_SLOT + timedelta(minutes=lease_minutes)
    )
    job.save(update_fields=("status", "lease_token", "lease_expires_at"))
    phases["collection"]()
    assert provider_ids <= collection_messages(broker)


def test_a_cycle_that_crosses_an_update_time_keeps_its_original_cutoff(
    scheduled_plant: tuple[System, Plant, CollectionSchedule], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, _ = scheduled_plant
    enroll(system, plant, monkeypatch)
    cutoff = SLOT - timedelta(seconds=1)
    monkeypatch.setattr(timezone, "now", lambda: cutoff)
    broker = StubBroker()
    phases = dict(dispatcher.phases(register_actors(broker)))
    phases["method"]()
    after = SLOT + timedelta(seconds=1)
    monkeypatch.setattr(timezone, "now", lambda: after)
    monkeypatch.setattr(runtime, "datetime", SimpleNamespace(now=lambda _: after))
    phases["collection"]()

    due_jobs = CollectionJob.objects.filter(binding=system.binding, scheduled_for=SLOT)
    assert not due_jobs.exists()
    assert not MethodSlotJob.objects.filter(plant=plant, slot_at=SLOT).exists()


def test_forecast_and_email_phases_precede_provider_collection(
    scheduled_plant: tuple[System, Plant, CollectionSchedule], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, _ = scheduled_plant
    enroll(system, plant, monkeypatch)
    CollectionJob.objects.create(
        binding=system.binding,
        endpoint="forecasts",
        scheduled_for=SLOT,
        available_at=SLOT,
        target_date=SLOT.date() + timedelta(days=1),
        status="succeeded",
    )
    CollectionJob.objects.create(
        binding=system.binding,
        endpoint="estimated_actuals",
        scheduled_for=SLOT - timedelta(hours=1),
        available_at=SLOT,
        target_date=SLOT.date(),
    )
    monkeypatch.setattr(timezone, "now", lambda: AFTER_SLOT)
    monkeypatch.setattr(runtime, "datetime", SimpleNamespace(now=lambda _: AFTER_SLOT))
    sent: list[str] = []

    class RecordingBroker(StubBroker):
        def enqueue(self, message: Message, *, delay: int | None = None) -> Message:
            sent.append(message.actor_name)
            return super().enqueue(message, delay=delay)

    broker = RecordingBroker()
    monkeypatch.setattr(dispatcher, "make_broker", lambda: broker)
    call_command("dispatch")

    assert sent.index(METHOD_ISSUE.actor) < sent.index(COLLECTION.actor), sent


def test_dispatcher_orders_the_forecast_and_email_phases_before_provider_collection() -> None:
    assert tuple(name for name, _ in dispatcher.phases(register_actors(StubBroker()))) == (
        "method",
        "notifications",
        "collection",
        "calibration",
        "retention",
        "metering",
    )


@pytest.mark.parametrize("guard", ["unenrolled", "earlier-slot", "off", "trashed"])
def test_only_an_eligible_method_job_of_the_same_region_and_slot_holds_collection(
    scheduled_plant: tuple[System, Plant, CollectionSchedule],
    monkeypatch: pytest.MonkeyPatch,
    guard: str,
) -> None:
    system, plant, schedule = scheduled_plant
    enqueue_due(AFTER_SLOT)
    provider_jobs = set(
        CollectionJob.objects.filter(binding=system.binding, scheduled_for=SLOT).values_list(
            "pk", flat=True
        )
    )
    assert len(provider_jobs) == 2
    if guard != "unenrolled":
        enroll(system, plant, monkeypatch)
        pending_slot(plant, SLOT - timedelta(hours=1) if guard == "earlier-slot" else SLOT)
    if guard == "off":
        CollectionSchedule.objects.filter(pk=schedule.pk).update(enabled=False)
    elif guard == "trashed":
        trash_region(system.member, system.tenant.pk, system.region.pk)
    monkeypatch.setattr(timezone, "now", lambda: AFTER_SLOT)
    monkeypatch.setattr(runtime, "datetime", SimpleNamespace(now=lambda _: AFTER_SLOT))
    broker = StubBroker()
    dict(dispatcher.phases(register_actors(broker)))["collection"]()
    assert collection_messages(broker) & provider_jobs == (
        set() if guard == "trashed" else provider_jobs
    )


@pytest.mark.parametrize("after_midnight", [0, 30])
def test_nightly_history_can_publish_while_the_method_job_is_pending(
    scheduled_plant: tuple[System, Plant, CollectionSchedule],
    monkeypatch: pytest.MonkeyPatch,
    after_midnight: int,
) -> None:
    system, plant, schedule = scheduled_plant
    enroll(system, plant, monkeypatch)
    midnight = SLOT.replace(hour=21, minute=0) - timedelta(days=1)
    slot = midnight + timedelta(minutes=after_midnight)
    schedule.times = [f"00:{after_midnight:02d}"]
    schedule.save(update_fields=("times",))
    now = slot + timedelta(seconds=5)
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(runtime, "datetime", SimpleNamespace(now=lambda _: now))
    pending_slot(plant, slot)
    broker = StubBroker()
    dict(dispatcher.phases(register_actors(broker)))["collection"]()

    nightly = CollectionJob.objects.get(
        binding=system.binding, endpoint="estimated_actuals", scheduled_for=midnight
    )
    jobs = CollectionJob.objects.filter(binding=system.binding, scheduled_for=slot).exclude(
        pk=nightly.pk
    )
    assert set(jobs.values_list("endpoint", flat=True)) == (
        {"forecasts", "estimated_actuals"} if after_midnight else {"forecasts"}
    )
    sent = collection_messages(broker)
    assert nightly.pk in sent
    assert sent.isdisjoint(jobs.values_list("pk", flat=True))


@pytest.mark.parametrize("count", [1, 3])
def test_ready_collection_selection_uses_one_statement(
    scheduled_plant: tuple[System, Plant, CollectionSchedule], count: int
) -> None:
    system, _, schedule = scheduled_plant
    for _ in range(count - 1):
        region, binding = sibling(system)
        CollectionSchedule.objects.create(region=region, times=schedule.times, effective_from=NOW)
        CollectionJob.objects.create(
            binding=binding,
            scheduled_for=NOW,
            available_at=NOW,
            target_date=NOW.date() + timedelta(days=1),
        )
    enqueue_due(AFTER_SLOT)
    with CaptureQueriesContext(connection) as queries:
        assert len(pending_job_ids(AFTER_SLOT)) == count * 2
    assert len(queries) == 1
