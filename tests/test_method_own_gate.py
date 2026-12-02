from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from django.conf import LazySettings
from django.db import connection
from django.db.models import F
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.forecasts.models import CollectionJob, CollectionSchedule
from pyracast.forecasts.timing import update_timing
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.runtime import Scope, _claim, deliver_method_issue
from pyracast.method_forecasts.scheduler import dispatch_method_issues
from pyracast.orchestration.kinds import METHOD_ISSUE, register_actors
from pyracast.plants.models import MethodIssue, Plant
from pyracast.regions.models import Region, approved_at_current_revision
from pyracast.trash import trash_region
from tests.support.domain import NOW, System
from tests.support.method_issues import (
    SLOT,
    enroll,
    fake_version,
    neutral_plant,
    pending_slot,
    recorded_access,
    weather_transport,
)
from tests.support.morning import weather
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

MORNING = SLOT.replace(hour=5, minute=40)
EARLY = SLOT - timedelta(hours=1)
TIMES = ("08:50", "09:50")
FIVE_SECONDS = timedelta(seconds=5)


@pytest.fixture
def scheduled_plant(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant, CollectionSchedule]:
    system, plant = neutral_plant(monkeypatch)
    schedule = CollectionSchedule.objects.create(
        region=system.region, times=list(TIMES), effective_from=NOW
    )
    return system, plant, schedule


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> None:
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch, weather)
    fake_version(monkeypatch)


@pytest.mark.parametrize(
    "fault",
    ["disabled", "unauthorized", "rotated", "quota-one", "quota-two", "refused", "blocked"],
)
def test_forecasts_issue_once_in_the_morning_during_provider_faults(
    scheduled_plant: tuple[System, Plant, CollectionSchedule],
    monkeypatch: pytest.MonkeyPatch,
    worker: None,
    fault: str,
) -> None:
    system, plant, _ = scheduled_plant
    enroll(system, plant, monkeypatch)
    account = system.account
    changes: dict[str, dict[str, object]] = {
        "disabled": {"enabled": False},
        "unauthorized": {"authorized_at": None},
        "rotated": {"credential_revision": account.credential_revision + 1},
        "quota-one": {"daily_quota": 1},
        "quota-two": {"daily_quota": 2},
        "refused": {"authentication_failed_revision": account.credential_revision},
        "blocked": {"request_blocked_until": SLOT + timedelta(days=1)},
    }
    type(account).objects.filter(pk=account.pk).update(**changes[fault])
    broker = StubBroker()
    actor = register_actors(broker)[METHOD_ISSUE.actor]

    now = MORNING + FIVE_SECONDS
    monkeypatch.setattr(timezone, "now", lambda: now)
    assert dispatch_method_issues(actor, now).published == 1
    assert list(MethodSlotJob.objects.filter(plant=plant).values_list("slot_at", flat=True)) == [
        MORNING
    ]
    job = MethodSlotJob.objects.get(plant=plant, slot_at=MORNING)
    assert Message.decode(broker.queues[actor.queue_name].get_nowait()).args == (job.pk,)
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert job.status == "succeeded"
    assert list(
        MethodIssue.objects.filter(plant=plant, slot_at=MORNING)
        .order_by("target_date")
        .values_list("target_date", "status")
    ) == [(MORNING.date() + timedelta(days=day), "issued") for day in range(3)]
    for saved_slot in (EARLY, SLOT):
        dispatch_method_issues(actor, saved_slot + FIVE_SECONDS)
    assert not MethodSlotJob.objects.filter(plant=plant, slot_at__in=(EARLY, SLOT)).exists()


@pytest.mark.parametrize(
    ("status", "lease_minutes"),
    [
        ("pending", None),
        ("running", 5),
        ("running", -1),
        ("retry", None),
        ("succeeded", None),
        ("failed", None),
        ("stale", None),
        (None, None),
    ],
    ids=["pending", "running", "expired", "retry", "succeeded", "failed", "stale", "absent"],
)
def test_method_publication_is_independent_of_same_slot_collection(
    scheduled_plant: tuple[System, Plant, CollectionSchedule],
    monkeypatch: pytest.MonkeyPatch,
    status: str | None,
    lease_minutes: int | None,
) -> None:
    system, plant, _ = scheduled_plant
    enroll(system, plant, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: MORNING + FIVE_SECONDS)
    if status is not None:
        CollectionJob.objects.create(
            binding=system.binding,
            endpoint="forecasts",
            scheduled_for=MORNING,
            available_at=MORNING,
            target_date=MORNING.date() + timedelta(days=1),
            status=status,
            lease_token=None if lease_minutes is None else uuid4(),
            lease_expires_at=None
            if lease_minutes is None
            else MORNING + timedelta(minutes=lease_minutes),
        )
    broker = StubBroker()
    actor = register_actors(broker)[METHOD_ISSUE.actor]
    assert dispatch_method_issues(actor, MORNING + FIVE_SECONDS).published == 1
    job = MethodSlotJob.objects.get(plant=plant, slot_at=MORNING)
    assert Message.decode(broker.queues[actor.queue_name].get_nowait()).args == (job.pk,)
    assert broker.queues[actor.queue_name].empty()


@pytest.mark.parametrize(
    "state", ["pending", "suspended", "moved", "trashed", "off", "unqualified", "unenrolled"]
)
def test_only_enrolled_plants_with_current_approval_in_qualified_zones_get_jobs(
    scheduled_plant: tuple[System, Plant, CollectionSchedule],
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    system, plant, schedule = scheduled_plant
    if state != "unenrolled":
        enroll(system, plant, monkeypatch)
    regions = Region.objects.filter(pk=system.region.pk)
    if state in {"pending", "suspended"}:
        regions.update(status=state)
    elif state == "moved":
        regions.update(revision=F("revision") + 1)
    elif state == "trashed":
        trash_region(system.member, system.tenant.pk, system.region.pk)
    elif state == "off":
        CollectionSchedule.objects.filter(pk=schedule.pk).update(enabled=False)
    elif state == "unqualified":
        regions.update(timezone="Europe/Berlin")
    now = MORNING + FIVE_SECONDS
    monkeypatch.setattr(timezone, "now", lambda: now)
    actor = register_actors(StubBroker())[METHOD_ISSUE.actor]
    assert dispatch_method_issues(actor, now).published == int(state == "off")
    assert list(MethodSlotJob.objects.values_list("plant_id", "slot_at")) == (
        [(plant.pk, MORNING)] if state == "off" else []
    )


@pytest.mark.parametrize(
    ("change", "slot"),
    [
        ("moved", MORNING),
        ("unqualified", MORNING),
        ("off", MORNING),
        ("off-clock", EARLY),
        ("off-clock", SLOT),
    ],
    ids=["moved", "unqualified", "off", "05:50", "06:50"],
)
def test_claim_rechecks_approval_and_the_morning_clock(
    scheduled_plant: tuple[System, Plant, CollectionSchedule],
    monkeypatch: pytest.MonkeyPatch,
    worker: None,
    change: str,
    slot: datetime,
) -> None:
    system, plant, schedule = scheduled_plant
    enroll(system, plant, monkeypatch)
    now = slot + FIVE_SECONDS
    monkeypatch.setattr(timezone, "now", lambda: now)
    job = pending_slot(plant, slot)
    if change == "moved":
        Region.objects.filter(pk=system.region.pk).update(revision=F("revision") + 1)
    elif change == "unqualified":
        Region.objects.filter(pk=system.region.pk).update(timezone="Europe/Berlin")
    elif change == "off":
        CollectionSchedule.objects.filter(pk=schedule.pk).update(enabled=False, effective_from=now)

    deliver_method_issue(job.pk)
    job.refresh_from_db()
    if change == "off":
        assert (job.status, job.last_error, job.finished_at, job.attempts) == (
            "succeeded",
            "",
            now,
            0,
        )
        assert (
            MethodIssue.objects.filter(plant=plant, slot_at=MORNING, status="issued").count() == 3
        )
        return
    if change in {"moved", "unqualified"}:
        assert (job.status, job.last_error, job.finished_at, job.attempts) == (
            "pending",
            "",
            None,
            0,
        )
    else:
        assert (job.status, job.last_error, job.finished_at, job.attempts) == (
            "stale",
            "schedule_changed",
            now,
            0,
        )
    assert not MethodIssue.objects.exists()


@pytest.mark.parametrize("state", ["approved", "pending", "suspended", "moved", "trashed", "off"])
def test_update_timing_follows_active_approval_and_the_schedule(
    scheduled_plant: tuple[System, Plant, CollectionSchedule], state: str
) -> None:
    system, _, schedule = scheduled_plant
    regions = Region.objects.filter(pk=system.region.pk)
    if state == "pending":
        regions.update(status=state, approved_binding=None)
    elif state == "suspended":
        regions.update(status=state)
    elif state == "moved":
        regions.update(revision=F("revision") + 1)
    elif state == "trashed":
        trash_region(system.member, system.tenant.pk, system.region.pk)
    elif state == "off":
        schedule.enabled = False
        schedule.save(update_fields=("enabled",))
    region = regions.select_related("approved_binding").get()
    eligible = regions.active().filter(approved_at_current_revision()).exists() and schedule.enabled
    assert (update_timing(region, schedule) is not None) == eligible


def test_update_timing_uses_the_saved_clocks_without_a_quota_cut(
    scheduled_plant: tuple[System, Plant, CollectionSchedule],
) -> None:
    system, _, schedule = scheduled_plant
    region = Region.objects.select_related("approved_binding").get(pk=system.region.pk)
    type(system.account).objects.filter(pk=system.account.pk).update(daily_quota=1)
    approval = CollectionJob.objects.get(binding=system.binding, endpoint="forecasts")
    timing = update_timing(region, None)
    assert timing is not None
    assert (timing.times, timing.effective_from, timing.first_job_id) == (
        ("16:00",),
        approval.scheduled_for,
        approval.pk,
    )
    schedule.effective_from = approval.scheduled_for - timedelta(seconds=1)
    timing = update_timing(region, schedule)
    assert timing is not None
    assert (timing.times, timing.effective_from) == (TIMES, approval.scheduled_for)
    schedule.effective_from = approval.scheduled_for + timedelta(seconds=1)
    timing = update_timing(region, schedule)
    assert timing is not None
    assert (timing.times, timing.effective_from) == (TIMES, schedule.effective_from)


@pytest.mark.parametrize("count", [1, 3])
def test_method_scheduling_and_claim_read_only_the_approval_slot_from_collection(
    scheduled_plant: tuple[System, Plant, CollectionSchedule],
    monkeypatch: pytest.MonkeyPatch,
    count: int,
) -> None:
    system, plant, schedule = scheduled_plant
    schedule.effective_from = MORNING
    schedule.save(update_fields=("effective_from",))
    enroll(system, plant, monkeypatch)
    for _ in range(count - 1):
        other = sibling_plant(system)
        enroll(system, other, monkeypatch)
        CollectionSchedule.objects.create(
            region=other.region, times=list(TIMES), effective_from=MORNING
        )
        binding = other.region.approved_binding
        assert binding is not None
        CollectionJob.objects.create(
            binding=binding,
            scheduled_for=NOW,
            available_at=NOW,
            target_date=NOW.date() + timedelta(days=1),
        )
    actor = register_actors(StubBroker())[METHOD_ISSUE.actor]
    monkeypatch.setattr(timezone, "now", lambda: MORNING - timedelta(seconds=1))
    with CaptureQueriesContext(connection) as idle:
        assert dispatch_method_issues(actor, MORNING - timedelta(seconds=1)).published == 0
    monkeypatch.setattr(timezone, "now", lambda: MORNING + FIVE_SECONDS)
    with CaptureQueriesContext(connection) as due:
        assert dispatch_method_issues(actor, MORNING + FIVE_SECONDS).published == count
    job = MethodSlotJob.objects.get(plant=plant, slot_at=MORNING)
    with CaptureQueriesContext(connection) as claim:
        assert _claim(Scope(job.pk, plant.pk, system.region.pk, system.tenant.pk)) is not None

    counts = (len(idle), len(due), len(claim))
    limits = {1: (5, 10, 13), 3: (11, 26, 13)}[count]
    assert all(actual <= limit for actual, limit in zip(counts, limits, strict=True)), counts
    queries = [str(row["sql"]) for batch in (idle, due, claim) for row in batch.captured_queries]
    assert not [sql for sql in queries if "connections_provideraccount" in sql], counts
    approval_reads = [sql for sql in queries if "forecasts_collectionjob" in sql]
    assert len(approval_reads) == 2 * count + 1
    assert all('ORDER BY "forecasts_collectionjob"."created_at"' in sql for sql in approval_reads)
