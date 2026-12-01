from datetime import UTC, date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError, OperationalError, connection, transaction

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.db import read_snapshot, violated_constraint
from pyracast.errors import (
    ConflictError,
    DomainError,
    ErrorCode,
    ForbiddenError,
    retryable_database_code,
)
from pyracast.forecasts.models import CollectionSchedule
from pyracast.local_time import local_slot
from pyracast.plants.models import MethodIssueOrigin, MountingType, Plant, PlantConfiguration
from pyracast.trash import trash_region
from tests.support.concurrency import behind_open_transaction, row_locked_elsewhere
from tests.support.method_issues import enroll, neutral_plant, pending_slot
from tests.support.retrospective import DAY, NOW, SLOT, TIMES, held_issue, retrospective_plant
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("boundary", ["today", "facts", "job", "live", "retrospective", "history"])
def test_the_period_ends_before_live_work_and_starts_after_weather_and_meter_history(
    monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    from pyracast.method_forecasts.retrospective import Period, computable_period

    system, plant = neutral_plant(monkeypatch)
    plant.refresh_from_db()
    CollectionSchedule.objects.create(region=system.region, times=list(TIMES), effective_from=NOW)
    facts = enroll(system, plant, monkeypatch, at=SLOT if boundary == "facts" else NOW)
    first, last = date(2026, 4, 4), date(2026, 11, 30)
    if boundary == "history":
        first = date(2026, 6, 30)
        type(facts).objects.create(
            plant=plant,
            revision=2,
            altitude_m=1000,
            history_from=date(2026, 5, 1),
            facts=[{"first_day": "2026-05-01", "dc_mw": 92, "export_limit_mw": 70}],
            recorded_at=NOW,
            actor=system.admin,
            reason="Revised history start",
        )
    elif boundary == "job":
        pending_slot(plant, SLOT)
        pending_slot(plant, SLOT + timedelta(days=2))
        last = DAY - timedelta(days=1)
    elif boundary == "facts":
        last = DAY - timedelta(days=1)
    elif boundary == "live":
        held_issue(facts, origin=MethodIssueOrigin.LIVE)
        last = DAY - timedelta(days=1)
    elif boundary == "retrospective":
        held_issue(facts)
    assert computable_period(plant, NOW) == Period(first, last, TIMES)


@pytest.mark.parametrize(
    "missing", ["facts", "configuration", "tracking", "collecting", "days", "active"]
)
def test_the_period_requires_an_active_collecting_tracking_plant_with_eligible_days(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    from pyracast.method_forecasts.retrospective import computable_period

    if missing == "facts":
        _, plant = neutral_plant(monkeypatch)
    else:
        system, plant, _ = retrospective_plant(monkeypatch)
        if missing == "configuration":
            Plant.objects.filter(pk=plant.pk).update(current_configuration=None)
        elif missing == "tracking":
            PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
                mounting_type=MountingType.FIXED
            )
        elif missing == "collecting":
            CollectionSchedule.objects.filter(region=system.region).update(enabled=False)
        elif missing == "days":
            pending_slot(plant, datetime(2026, 4, 3, 6, 50, tzinfo=UTC))
        else:
            trash_region(system.member, system.tenant.pk, system.region.pk)
    plant.refresh_from_db()
    assert computable_period(plant, NOW) is None


@pytest.mark.parametrize("role", ["viewer", "administrator", "staff", "inactive"])
def test_only_platform_administrators_can_start_a_calculation(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    from pyracast.method_forecasts.retrospective import start_retrospective

    from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit

    system, _, facts = retrospective_plant(monkeypatch)
    if role == "administrator":
        assert (
            Membership.objects.get(tenant=system.tenant, user=system.member).role
            == WorkspaceRole.ADMIN
        )
        actor = system.member
    else:
        actor = User.objects.create(
            username=role,
            is_staff=role in {"staff", "inactive"},
            is_superuser=role == "inactive",
            is_active=role != "inactive",
        )
        if role == "viewer":
            Membership.objects.create(tenant=system.tenant, user=actor, role=WorkspaceRole.VIEWER)
    with pytest.raises(ForbiddenError) as error:
        start_retrospective(
            actor, system.region.pk, DAY, DAY, TIMES, expected_facts=facts.pk, now=NOW
        )
    assert error.value.code == ErrorCode.PLATFORM_ADMIN_REQUIRED
    assert not RetrospectiveRequest.objects.exists()
    assert not RetrospectiveUnit.objects.exists()


@pytest.mark.parametrize(
    ("case", "code", "field"),
    [
        ("stale", ErrorCode.CONFLICT, None),
        ("early", ErrorCode.DATE_OUT_OF_RANGE, "first_day"),
        ("late", ErrorCode.DATE_OUT_OF_RANGE, "last_day"),
        ("today", ErrorCode.DATE_OUT_OF_RANGE, "last_day"),
        ("reversed", ErrorCode.DATE_OUT_OF_RANGE, "last_day"),
        ("job", ErrorCode.DATE_OUT_OF_RANGE, "last_day"),
        ("foreign", ErrorCode.INVALID_REQUEST, "times"),
        ("repeated", ErrorCode.INVALID_REQUEST, "times"),
        ("empty", ErrorCode.INVALID_REQUEST, "times"),
        ("large", ErrorCode.INVALID_REQUEST, "last_day"),
        ("trashed", ErrorCode.NOT_FOUND, None),
    ],
)
def test_invalid_calculations_store_neither_a_request_nor_units(
    monkeypatch: pytest.MonkeyPatch, case: str, code: ErrorCode, field: str | None
) -> None:
    from pyracast.method_forecasts import retrospective
    from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit

    system, plant, facts = retrospective_plant(monkeypatch)
    first = last = DAY
    now = NOW
    times = TIMES[:1]
    if case == "early":
        first = date(2026, 4, 3)
    elif case == "late":
        held_issue(facts, origin=MethodIssueOrigin.LIVE)
    elif case == "today":
        last = NOW.date()
    elif case == "reversed":
        last -= timedelta(days=1)
    elif case == "job":
        pending_slot(plant, SLOT)
    elif case == "foreign":
        times = ("10:50",)
    elif case == "repeated":
        times = (TIMES[0], TIMES[0])
    elif case == "empty":
        times = ()
    elif case == "large":
        first = date(2026, 4, 4)
        last = first + timedelta(days=retrospective.MAX_UNITS)
        now = datetime.combine(last + timedelta(days=2), NOW.timetz())
        pending_slot(plant, now)
    elif case == "trashed":
        trash_region(system.member, system.tenant.pk, system.region.pk)
    with pytest.raises(DomainError) as error:
        retrospective.start_retrospective(
            system.admin,
            system.region.pk,
            first,
            last,
            times,
            expected_facts=facts.pk + int(case == "stale"),
            now=now,
        )
    assert (error.value.code, error.value.field) == (code, field)
    if case == "trashed":
        assert error.value.status == 404
    assert not RetrospectiveRequest.objects.exists()
    assert not RetrospectiveUnit.objects.exists()


def test_a_plant_locked_elsewhere_refuses_start_without_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.retrospective import start_retrospective

    from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit

    system, plant, facts = retrospective_plant(monkeypatch)
    with row_locked_elsewhere(Plant, plant.pk), pytest.raises(OperationalError) as error:
        start_retrospective(
            system.admin, system.region.pk, DAY, DAY, TIMES, expected_facts=facts.pk, now=NOW
        )
    assert retryable_database_code(error.value) == ErrorCode.BUSY
    assert not RetrospectiveRequest.objects.exists()
    assert not RetrospectiveUnit.objects.exists()


@pytest.mark.parametrize("all_held", [False, True])
def test_start_pins_its_own_facts_and_marks_held_updates_done(
    monkeypatch: pytest.MonkeyPatch, all_held: bool
) -> None:
    from pyracast.method_forecasts.retrospective import start_retrospective

    system, _, facts = retrospective_plant(monkeypatch)
    other = sibling_plant(system)
    enroll(system, other, monkeypatch, at=NOW + timedelta(seconds=1))
    held_issue(facts)
    early = SLOT - timedelta(hours=1)
    if all_held:
        held_issue(facts, slot=early)
    request = start_retrospective(
        system.admin, system.region.pk, DAY, DAY, TIMES, expected_facts=facts.pk, now=NOW
    )
    assert (request.facts_id, request.actor_id, request.created_at) == (
        facts.pk,
        system.admin.pk,
        NOW,
    )
    assert request.times == list(TIMES)
    assert (request.status, request.finished_at) == (
        ("finished", NOW) if all_held else ("open", None)
    )
    assert list(
        request.units.order_by("slot_at").values_list("target_date", "slot_at", "status", "outcome")
    ) == [
        (DAY, early, "done" if all_held else "pending", "already_there" if all_held else ""),
        (DAY, SLOT, "done", "already_there"),
    ]


def test_a_missing_wall_time_has_no_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.method_forecasts.retrospective import start_retrospective

    system, _, facts = retrospective_plant(monkeypatch, times=("02:30", "09:50"))
    system.region.timezone = system.binding.timezone = "Australia/Sydney"
    system.region.save(update_fields=("timezone",))
    system.binding.save(update_fields=("timezone",))
    day = date(2026, 10, 5)
    request = start_retrospective(
        system.admin,
        system.region.pk,
        day,
        day,
        ("02:30", "09:50"),
        expected_facts=facts.pk,
        now=NOW,
    )
    assert list(request.units.values_list("target_date", "slot_at")) == [
        (day, datetime(2026, 10, 3, 22, 50, tzinfo=UTC))
    ]


def test_two_connections_can_start_only_one_open_request(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.method_forecasts.retrospective import start_retrospective

    from pyracast.method_forecasts.models import RetrospectiveRequest

    system, _, facts = retrospective_plant(monkeypatch)

    def start() -> RetrospectiveRequest:
        return start_retrospective(
            system.admin, system.region.pk, DAY, DAY, TIMES, expected_facts=facts.pk, now=NOW
        )

    def contend() -> None:
        with pytest.raises(OperationalError) as busy:
            start()
        assert retryable_database_code(busy.value) == ErrorCode.BUSY

    first, _ = behind_open_transaction(start, contend)
    with pytest.raises(ConflictError) as already_open:
        start()
    assert already_open.value.code == ErrorCode.PENDING_REQUEST_LIMIT
    assert list(RetrospectiveRequest.objects.values_list("pk", flat=True)) == [first.pk]
    assert first.units.count() == 2


@pytest.mark.parametrize(
    ("change", "constraint"),
    [
        ({}, "retrospectiverequest_open_plant_uniq"),
        (
            {"status": "finished", "finished_at": NOW, "first_day": DAY + timedelta(days=1)},
            "retrospectiverequest_days_chk",
        ),
        ({"finished_at": NOW}, "retrospectiverequest_finished_chk"),
    ],
)
def test_postgresql_refuses_an_invalid_request(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, object], constraint: str
) -> None:
    from pyracast.method_forecasts.retrospective import start_retrospective

    system, plant, facts = retrospective_plant(monkeypatch)
    if not change:
        start_retrospective(
            system.admin, system.region.pk, DAY, DAY, TIMES, expected_facts=facts.pk, now=NOW
        )
    values: dict[str, object] = {
        "plant_id": plant.pk,
        "facts_id": facts.pk,
        "actor_id": system.admin.pk,
        "first_day": DAY,
        "last_day": DAY,
        "created_at": NOW,
        "status": "open",
        "finished_at": None,
    }
    with (
        pytest.raises(IntegrityError) as error,
        transaction.atomic(),
        connection.cursor() as cursor,
    ):
        cursor.execute(
            "INSERT INTO method_forecasts_retrospectiverequest "
            "(plant_id, facts_id, actor_id, first_day, last_day, times, created_at, "
            "status, finished_at) "
            "VALUES (%(plant_id)s, %(facts_id)s, %(actor_id)s, %(first_day)s, %(last_day)s, "
            "'[\"09:50\"]', %(created_at)s, %(status)s, %(finished_at)s)",
            values | change,
        )
    assert violated_constraint(error.value) == constraint


@pytest.mark.parametrize(
    ("change", "constraint"),
    [
        ({"status": "done", "finished_at": NOW}, "retrospectiveunit_finished_chk"),
        ({"outcome": "computed"}, "retrospectiveunit_finished_chk"),
        ({"reason": "method_error"}, "retrospectiveunit_refusal_chk"),
        (
            {"status": "done", "outcome": "not_computed", "reason": "issued", "finished_at": NOW},
            "retrospectiveunit_reason_chk",
        ),
        ({"lease_token": uuid4(), "lease_expires_at": NOW}, "retrospectiveunit_lease_chk"),
        ({"slot_at": SLOT}, "retrospectiveunit_request_slot_uniq"),
    ],
)
def test_postgresql_refuses_an_invalid_unit(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, object], constraint: str
) -> None:
    from pyracast.method_forecasts.retrospective import start_retrospective

    system, _, facts = retrospective_plant(monkeypatch)
    request = start_retrospective(
        system.admin, system.region.pk, DAY, DAY, TIMES[1:], expected_facts=facts.pk, now=NOW
    )
    values: dict[str, object] = {
        "request_id": request.pk,
        "target_date": DAY,
        "slot_at": SLOT - timedelta(hours=1),
        "status": "pending",
        "outcome": "",
        "reason": "",
        "attempts": 0,
        "lease_token": None,
        "lease_expires_at": None,
        "available_at": NOW,
        "finished_at": None,
    }
    with (
        pytest.raises(IntegrityError) as error,
        transaction.atomic(),
        connection.cursor() as cursor,
    ):
        cursor.execute(
            "INSERT INTO method_forecasts_retrospectiveunit "
            "(request_id, target_date, slot_at, status, outcome, reason, attempts, lease_token, "
            "lease_expires_at, available_at, finished_at) VALUES "
            "(%(request_id)s, %(target_date)s, %(slot_at)s, %(status)s, %(outcome)s, %(reason)s, "
            "%(attempts)s, %(lease_token)s, %(lease_expires_at)s, "
            "%(available_at)s, %(finished_at)s)",
            values | change,
        )
    assert violated_constraint(error.value) == constraint


def test_page_shows_progress_and_reasons_for_recent_requests_without_forecast_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import asdict

    from pyracast.method_forecasts.retrospective import retrospective_page, start_retrospective

    from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit

    system, plant, facts = retrospective_plant(monkeypatch)
    for days in range(1, 12):
        stamp = NOW - timedelta(days=days)
        RetrospectiveRequest.objects.create(
            plant=plant,
            facts=facts,
            actor=system.admin,
            first_day=DAY,
            last_day=DAY,
            times=list(TIMES),
            created_at=stamp,
            status="finished",
            finished_at=stamp,
        )
    held_issue(facts)
    first, last = date(2026, 4, 4), date(2026, 11, 30)
    with read_snapshot():
        before = retrospective_page(system.region.pk, NOW)
    assert before is not None
    assert before.default_times == TIMES[1:]
    assert not before.settled
    assert before.expected_facts == facts.pk
    request = start_retrospective(
        system.admin, system.region.pk, DAY, DAY, TIMES, expected_facts=facts.pk, now=NOW
    )
    request.units.filter(status="pending").update(
        status="done",
        outcome="not_computed",
        reason="too_few_members",
        finished_at=NOW,
    )
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        for clock in TIMES:
            slot = local_slot(day - timedelta(days=1), clock, ZoneInfo(system.region.timezone))
            assert slot is not None
            if day != DAY:
                held_issue(facts, day=day, slot=slot)
    assert RetrospectiveUnit.objects.filter(request=request).count() == 2
    with read_snapshot():
        page = retrospective_page(system.region.pk, NOW)
    assert page is not None
    assert page.current is not None
    assert page.settled
    assert not page.default_times
    assert page.current.id == request.pk
    assert page.current.actor_name == system.admin.username
    assert (page.current.total, page.current.already_there, page.current.not_computed_count) == (
        2,
        1,
        1,
    )
    assert [(row.target_date, row.time, row.reason) for row in page.current.not_computed] == [
        (DAY, TIMES[0], "too_few_members")
    ]
    assert [row.created_at for row in page.recent] == [NOW - timedelta(days=i) for i in range(10)]
    data = repr(asdict(page))
    assert "steps" not in data
    assert "energy_mwh" not in data
