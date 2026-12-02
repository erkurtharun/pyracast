from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from django.db import connections
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.background.failures import PhaseOutcome
from pyracast.forecasts.models import CollectionSchedule
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.trash import trash_region
from tests.support.method_issues import SLOT, enroll
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)


def method_phase() -> tuple[StubBroker, Callable[[], PhaseOutcome]]:
    broker = StubBroker()
    actors = register_actors(broker)
    return broker, lambda: dict(phases(actors, timezone.now()))["method"]()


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

    monkeypatch.setattr(scheduler, "update_timing", unavailable)
    broker, dispatch = method_phase()
    first = dispatch()
    assert first == PhaseOutcome(published=1, error="method_plants_failed:1")
    assert Message.decode(broker.queues["method"].get_nowait()).args == (job.pk,)
    assert dispatch() == PhaseOutcome(published=1)
