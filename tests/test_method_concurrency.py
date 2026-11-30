from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from django.conf import LazySettings
from django.db import IntegrityError, connection, connections, transaction
from django.utils import timezone

from tests.support.method_issues import (
    SLOT,
    enroll,
    fake_version,
    neutral_plant,
    pending_slot,
    recorded_access,
    weather_transport,
)

pytestmark = pytest.mark.django_db(transaction=True)


def test_redelivery_while_the_slot_is_running_keeps_one_set_of_issues(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.runtime import deliver_method_issue

    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch)
    computing, finish = Event(), Event()

    def hold_computation() -> None:
        computing.set()
        assert finish.wait(timeout=5)

    inputs = fake_version(monkeypatch, before_return=hold_computation)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)

    def deliver() -> None:
        try:
            deliver_method_issue(job.pk)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as worker:
        first = worker.submit(deliver)
        try:
            assert computing.wait(timeout=5)
            deliver_method_issue(job.pk)
            assert not MethodIssue.objects.filter(plant=plant).exists()
        finally:
            finish.set()
        first.result(timeout=5)
    job.refresh_from_db()
    assert (len(inputs), job.attempts, job.status) == (1, 1, "succeeded")
    assert MethodIssue.objects.filter(plant=plant).count() == 2


def test_a_delivery_that_lost_its_lease_cannot_write_issues(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.models import MethodSlotJob
    from pyracast.method_forecasts.runtime import deliver_method_issue

    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)
    replacement = uuid4()

    def take_lease() -> None:
        assert MethodSlotJob.objects.filter(pk=job.pk).update(lease_token=replacement) == 1

    fake_version(monkeypatch, before_return=take_lease)
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.lease_token) == ("running", replacement)
    assert not MethodIssue.objects.filter(plant=plant).exists()


def test_postgresql_refuses_updates_to_facts_and_issues(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.runtime import deliver_method_issue

    from pyracast.plants.models import MethodIssue, PlantMethodFacts

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch)
    fake_version(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    deliver_method_issue(pending_slot(plant).pk)
    issue = MethodIssue.objects.filter(plant=plant).order_by("target_date").first()
    assert issue is not None

    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        PlantMethodFacts.objects.filter(pk=facts.pk).update(altitude_m=200)
    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        MethodIssue.objects.filter(pk=issue.pk).update(diagnostics={})
    with connection.cursor() as cursor:
        with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
            cursor.execute(
                "UPDATE plants_plantmethodfacts SET altitude_m = 200 WHERE id = %s", [facts.pk]
            )
        with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
            cursor.execute(
                "UPDATE plants_methodissue SET diagnostics = '{}' WHERE id = %s", [issue.pk]
            )
