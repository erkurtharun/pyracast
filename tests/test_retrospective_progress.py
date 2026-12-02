from datetime import UTC, datetime, timedelta
from importlib import import_module
from uuid import uuid4

import pytest

from pyracast.db import read_snapshot
from pyracast.forecasts.models import CollectionJob, CollectionSchedule
from pyracast.method_forecasts.models import RetrospectiveRequest
from pyracast.method_forecasts.retrospective import start_retrospective
from pyracast.method_forecasts.retrospective_throttle import live_priority
from pyracast.plants.models import MountingType, PlantConfiguration
from pyracast.regions.models import Region, RegionStatus
from tests.support.method_issues import enroll
from tests.support.retrospective import DAY, NOW, SLOT, TIMES, retrospective_plant
from tests.support.trash_operations import sibling_plant

DAY_STEP = timedelta(days=1)
MINUTE = timedelta(minutes=1)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("scenario", "state", "activity"),
    [
        ("finished", "finished", None),
        ("leased", "calculating", (DAY, "09:50")),
        ("leased_in_window", "calculating", (DAY, "09:50")),
        ("unapproved", "waiting_approval", None),
        ("in_window", "paused", None),
        ("collection_due", "paused", None),
        ("other_lease", "queued", None),
        ("other_due", "queued", None),
        ("retry_later", "waiting_retry", None),
        ("retry_due", "waiting", (DAY, "09:50")),
        ("expired_lease", "waiting", (DAY, "09:50")),
        ("pending", "waiting", (DAY, "09:50")),
    ],
)
def test_the_run_state_follows_the_dispatch_order(
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    state: str,
    activity: tuple[object, str] | None,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    request = start_retrospective(
        system.admin, system.region.pk, DAY, DAY, TIMES[1:], expected_facts=facts.pk, now=NOW
    )
    assert not live_priority(NOW)
    sample = NOW
    if scenario in {"in_window", "leased_in_window"}:
        sample = datetime(2026, 12, 2, 6, 50, tzinfo=UTC)
        assert live_priority(sample)
    if scenario == "collection_due":
        CollectionJob.objects.create(
            binding=system.binding,
            scheduled_for=sample,
            available_at=sample,
            target_date=sample.date() + DAY_STEP,
        )
        assert live_priority(sample)
    if scenario == "finished":
        request.units.update(status="done", outcome="computed", finished_at=sample)
        RetrospectiveRequest.objects.filter(pk=request.pk).update(
            status="finished", finished_at=sample
        )
    if scenario == "unapproved":
        Region.objects.filter(pk=system.region.pk).update(status=RegionStatus.PENDING)
    if scenario in {"leased", "leased_in_window", "expired_lease"}:
        expires = sample if scenario == "expired_lease" else sample + MINUTE
        request.units.update(status="running", lease_token=uuid4(), lease_expires_at=expires)
    if scenario in {"retry_later", "retry_due"}:
        available = sample + MINUTE if scenario == "retry_later" else sample
        request.units.update(status="retry", available_at=available)
    if scenario in {"other_lease", "other_due"}:
        other = sibling_plant(system)
        CollectionJob.objects.create(
            binding_id=other.region.approved_binding_id,
            target_date=NOW.date(),
            scheduled_for=NOW - DAY_STEP,
            available_at=NOW - DAY_STEP,
            status="succeeded",
        )
        PlantConfiguration.objects.filter(pk=other.current_configuration_id).update(
            mounting_type=MountingType.TRACKING
        )
        other.refresh_from_db()
        other_facts = enroll(system, other, monkeypatch, at=NOW)
        CollectionSchedule.objects.update_or_create(
            region=other.region,
            defaults={"times": list(TIMES), "enabled": True, "effective_from": NOW},
        )
        other_request = start_retrospective(
            system.admin,
            other.region_id,
            DAY,
            DAY,
            TIMES[1:],
            expected_facts=other_facts.pk,
            now=NOW - MINUTE,
        )
        if scenario == "other_lease":
            other_request.units.update(
                status="running", lease_token=uuid4(), lease_expires_at=sample + MINUTE
            )

    run_snapshot = import_module("pyracast.method_forecasts.retrospective_progress").run_snapshot
    with read_snapshot():
        snapshot = run_snapshot(
            system.region.pk, request.pk, now=sample, all_results=False, reason=None, page=1
        )
    assert snapshot is not None
    assert snapshot.state == state
    assert snapshot.now == sample
    item = snapshot.activity
    assert (None if item is None else (item.target_date, item.time)) == activity
    assert snapshot.minutes_left is None


@pytest.mark.parametrize(
    ("gaps", "remaining", "windows", "expected"),
    [
        ([30] * 9, 92, (), None),
        ([30] * 5 + [360] + [30] * 5, 92, (), 45),
        ([30] * 10, 12, ((2, 5), (20, 25)), 9),
        ([30] * 10, 12, ((-5, 2),), 8),
        ([30] * 10, 12, ((7, 12),), 6),
        ([180] * 10, 481, (), None),
    ],
)
def test_time_left_uses_recent_finishes_and_reachable_windows(
    gaps: list[int],
    remaining: int,
    windows: tuple[tuple[int, int], ...],
    expected: int | None,
) -> None:
    time_left = import_module("pyracast.method_forecasts.retrospective_progress").time_left
    finishes = [NOW - timedelta(seconds=sum(gaps))]
    for gap in gaps:
        finishes.append(finishes[-1] + timedelta(seconds=gap))
    intervals = tuple((NOW + start * MINUTE, NOW + end * MINUTE) for start, end in windows)
    assert time_left(NOW, remaining, tuple(finishes), intervals) == expected


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(569, 9), (2850, 50), (3840, 60), (7500, 130)],
)
def test_estimated_minutes_round_half_up(seconds: int, expected: int) -> None:
    rounded_minutes = import_module(
        "pyracast.method_forecasts.retrospective_progress"
    ).rounded_minutes
    assert rounded_minutes(timedelta(seconds=seconds)) == expected


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("case", "state", "minutes"),
    [
        ("protected_window", "paused", 45),
        ("live_job", "paused", None),
        ("window_and_live_job", "paused", None),
        ("waiting", "waiting", None),
    ],
)
def test_time_left_during_a_pause_requires_a_known_window_without_live_work(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    state: str,
    minutes: int | None,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    request = start_retrospective(
        system.admin,
        system.region.pk,
        DAY - 7 * DAY_STEP,
        DAY,
        TIMES,
        expected_facts=facts.pk,
        now=NOW,
    )
    sample = (
        datetime(2026, 12, 2, 6, 50, tzinfo=UTC)
        if case in {"protected_window", "window_and_live_job"}
        else NOW + DAY_STEP
    )
    if case in {"live_job", "window_and_live_job"}:
        CollectionJob.objects.create(
            binding=system.binding,
            scheduled_for=sample,
            available_at=sample,
            target_date=sample.date() + DAY_STEP,
        )
    finished = list(request.units.order_by("-target_date", "-slot_at")[:12])
    for index, unit in enumerate(finished):
        unit.status = "done"
        unit.outcome = "computed"
        unit.finished_at = sample - timedelta(seconds=(11 - index) * 30)
    request.units.bulk_update(finished, ["status", "outcome", "finished_at"])
    assert live_priority(sample) == (case != "waiting")
    run_snapshot = import_module("pyracast.method_forecasts.retrospective_progress").run_snapshot
    with read_snapshot():
        snapshot = run_snapshot(
            system.region.pk, request.pk, now=sample, all_results=False, reason=None, page=1
        )
    assert snapshot is not None
    assert snapshot.state == state
    assert snapshot.minutes_left == minutes


@pytest.mark.django_db(transaction=True)
def test_a_table_of_results_uses_the_saved_slot_in_the_plants_current_zone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    request = start_retrospective(
        system.admin, system.region.pk, DAY, DAY, TIMES[1:], expected_facts=facts.pk, now=NOW
    )
    request.units.update(
        status="running",
        lease_token=uuid4(),
        lease_expires_at=NOW,
    )
    assert request.units.get().slot_at == SLOT
    Region.objects.filter(pk=system.region.pk).update(timezone="UTC")
    run_snapshot = import_module("pyracast.method_forecasts.retrospective_progress").run_snapshot
    with read_snapshot():
        snapshot = run_snapshot(
            system.region.pk, request.pk, now=NOW, all_results=True, reason=None, page=1
        )
    assert snapshot is not None
    assert snapshot.clocks == ("06:50",)
    assert [(row.time, row.state) for row in snapshot.results] == [("06:50", "queued")]
