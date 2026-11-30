from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import connections
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.background.failures import PhaseOutcome
from pyracast.forecasts.models import CollectionJob, CollectionSchedule
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.trash import trash_region
from tests.support.method_issues import SLOT, enroll
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)


def method_phase() -> tuple[StubBroker, Callable[[], PhaseOutcome]]:
    broker = StubBroker()
    steps = phases(register_actors(broker))
    names = [name for name, _ in steps]
    index = names.index("collection")
    assert names[index + 1] == "method"
    return broker, steps[index + 1][1]


@pytest.mark.parametrize("clock", ["03:10", "22:40"])
def test_dispatch_uses_the_enrolled_plants_update_time(
    monkeypatch: pytest.MonkeyPatch, clock: str
) -> None:
    from pyracast.method_forecasts.models import MethodSlotJob

    system, plant = make_plant(monkeypatch)
    hour, minute = map(int, clock.split(":"))
    due = SLOT.replace(hour=hour, minute=minute) - timedelta(hours=3)
    CollectionSchedule.objects.update_or_create(
        region=system.region,
        defaults={"times": [clock], "enabled": True, "effective_from": due - timedelta(days=3)},
    )
    _, dispatch = method_phase()
    monkeypatch.setattr(timezone, "now", lambda: due - timedelta(seconds=1))
    dispatch()
    assert not MethodSlotJob.objects.exists()

    enroll(system, plant, monkeypatch, at=due - timedelta(hours=1))
    dispatch()
    assert not MethodSlotJob.objects.exists()

    monkeypatch.setattr(timezone, "now", lambda: due)
    dispatch()
    assert list(MethodSlotJob.objects.values_list("plant_id", "slot_at")) == [(plant.pk, due)]

    monkeypatch.setattr(timezone, "now", lambda: due + timedelta(days=1))
    dispatch()
    assert list(MethodSlotJob.objects.order_by("slot_at").values_list("status", "last_error")) == [
        ("stale", "superseded"),
        ("pending", ""),
    ]


@pytest.mark.parametrize("inactive", ["schedule_disabled", "trashed"])
def test_dispatch_skips_an_enrolled_plant_whose_region_cannot_collect(
    monkeypatch: pytest.MonkeyPatch, inactive: str
) -> None:
    from pyracast.method_forecasts.models import MethodSlotJob

    system, plant = make_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    CollectionSchedule.objects.update_or_create(
        region=system.region,
        defaults={
            "times": ["09:50"],
            "enabled": inactive != "schedule_disabled",
            "effective_from": SLOT - timedelta(days=3),
        },
    )
    if inactive == "trashed":
        trash_region(system.member, system.tenant.pk, system.region.pk)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    assert method_phase()[1]().published == 0
    assert not MethodSlotJob.objects.exists()


@pytest.mark.parametrize(
    ("status", "published"),
    [
        ("pending", 0),
        ("running", 0),
        ("retry", 1),
        ("succeeded", 1),
        ("failed", 1),
        ("stale", 1),
        (None, 1),
    ],
)
def test_solcast_gets_the_update_slot_first(
    monkeypatch: pytest.MonkeyPatch, status: str | None, published: int
) -> None:
    from pyracast.method_forecasts.models import MethodSlotJob

    system, plant = make_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    CollectionSchedule.objects.update_or_create(
        region=system.region,
        defaults={"times": ["09:50"], "enabled": True, "effective_from": SLOT - timedelta(days=3)},
    )
    if status is not None:
        CollectionJob.objects.create(
            binding=system.binding,
            endpoint="forecasts",
            scheduled_for=SLOT,
            available_at=SLOT,
            target_date=SLOT.date() + timedelta(days=1),
            status=status,
            lease_token=uuid4() if status == "running" else None,
            lease_expires_at=SLOT + timedelta(minutes=5) if status == "running" else None,
        )
    broker, dispatch = method_phase()
    assert dispatch().published == published
    job = MethodSlotJob.objects.get(plant=plant, slot_at=SLOT)
    queue = broker.queues["method"]
    assert queue.qsize() == published
    if published:
        assert Message.decode(queue.get_nowait()).args == (job.pk,)


def test_two_dispatchers_create_one_job_for_the_update_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.models import MethodSlotJob

    system, plant = make_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    CollectionSchedule.objects.update_or_create(
        region=system.region,
        defaults={"times": ["09:50"], "enabled": True, "effective_from": SLOT - timedelta(days=3)},
    )
    ready = Barrier(2)

    def dispatch() -> None:
        try:
            operation = method_phase()[1]
            ready.wait(timeout=5)
            operation()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as workers:
        for result in (workers.submit(dispatch), workers.submit(dispatch)):
            result.result(timeout=10)
    assert list(MethodSlotJob.objects.values_list("plant_id", "slot_at")) == [(plant.pk, SLOT)]


def test_a_plant_scheduling_failure_keeps_ready_jobs_publishable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts import scheduler
    from tests.support.method_issues import pending_slot

    system, plant = make_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    job = pending_slot(plant)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)

    def unavailable(*args: object) -> None:
        raise RuntimeError("Scheduling was interrupted")

    monkeypatch.setattr(scheduler, "collection_gate", unavailable)
    broker, dispatch = method_phase()
    first = dispatch()
    assert first == PhaseOutcome(published=1, error="method_plants_failed:1")
    assert Message.decode(broker.queues["method"].get_nowait()).args == (job.pk,)
    assert dispatch() == PhaseOutcome(published=1)
