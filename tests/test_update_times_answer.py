from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.test import Client
from django.utils import timezone, translation

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.connections.models import BindingHealth, ProviderAccount
from pyracast.forecasts.models import (
    CollectionJob,
    CollectionSchedule,
    ForecastSnapshot,
    RequestAttempt,
)
from pyracast.forecasts.schedule import configure_schedule
from pyracast.forecasts.validation import validate_binding
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.approval import approve_region
from pyracast.plants.models import MethodIssueOrigin, Plant, PlantMethodFacts
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.operations import configure_binding, submit_region
from pyracast.regions.review import set_review_status
from tests.support.domain import NOW, FakeAdapter, System, make_system
from tests.support.method_email import TODAY, TOMORROW, enroll_reminder, issue
from tests.support.method_email import method_email as method_email
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)

MIDNIGHT = datetime(2026, 11, 9, 21, tzinfo=UTC)
EARLY_UPDATE = datetime(2026, 11, 10, 5, 50, tzinfo=UTC)
LATE_UPDATE = EARLY_UPDATE + timedelta(hours=1)
AFTER_FIRST = EARLY_UPDATE + timedelta(minutes=20)
AFTER_LAST = LATE_UPDATE + timedelta(minutes=40)
SCHEDULE_KEYS = {
    "enabled",
    "times",
    "timezone",
    "effective_from",
    "state",
    "inactive_reason",
    "last_success_at",
    "next_collection_at",
    "max_forecast_times",
}


def schedule_url(system: System) -> str:
    return f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/collection-schedule/"


def client_for(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def read(
    system: System, client: Client, now: datetime, monkeypatch: pytest.MonkeyPatch
) -> tuple[bytes, dict[str, Any]]:
    monkeypatch.setattr(timezone, "now", lambda: now)
    response = client.get(schedule_url(system))
    assert response.status_code == 200, response.content
    payload: dict[str, Any] = response.json()
    return response.content, payload


def schedule_for(system: System) -> CollectionSchedule:
    return CollectionSchedule.objects.create(
        region=system.region, times=["08:50", "09:50"], effective_from=NOW
    )


def add_collection_activity(system: System) -> None:
    CollectionJob.objects.create(
        binding=system.binding, scheduled_for=NOW, available_at=NOW, target_date=TODAY
    )
    for endpoint, slot in (
        ("forecasts", NOW + timedelta(minutes=1)),
        ("estimated_actuals", MIDNIGHT),
    ):
        job = CollectionJob.objects.create(
            binding=system.binding,
            endpoint=endpoint,
            status="succeeded",
            scheduled_for=slot,
            available_at=slot,
            target_date=TODAY,
        )
        ForecastSnapshot.objects.create(
            job=job,
            binding=system.binding,
            collected_at=slot,
            raw_payload={},
            normalized_intervals=[],
            source_kind="forecast" if endpoint == "forecasts" else "estimated_actuals",
        )
    for slot in (MIDNIGHT + timedelta(minutes=10), AFTER_FIRST, AFTER_LAST):
        RequestAttempt.objects.create(
            provider_account=system.account,
            binding=system.binding,
            created_at=slot,
            utc_day=slot.date(),
            purpose="forecast",
        )
    CollectionJob.objects.create(
        binding=system.binding,
        endpoint="estimated_actuals",
        status="retry",
        scheduled_for=MIDNIGHT + timedelta(minutes=1),
        target_date=TODAY,
        available_at=MIDNIGHT + timedelta(minutes=45),
        retry_until=MIDNIGHT + timedelta(hours=9),
    )
    CollectionJob.objects.create(
        binding=system.binding,
        status="stale",
        last_error="binding_not_current",
        scheduled_for=EARLY_UPDATE,
        available_at=EARLY_UPDATE,
        target_date=TOMORROW,
    )
    CollectionJob.objects.create(
        binding=system.binding,
        status="running",
        scheduled_for=LATE_UPDATE,
        available_at=LATE_UPDATE,
        target_date=TOMORROW,
        lease_token=uuid4(),
        lease_expires_at=LATE_UPDATE + timedelta(minutes=5),
    )
    ProviderAccount.objects.filter(pk=system.account.pk).update(
        enabled=False,
        daily_quota=1,
        request_blocked_until=AFTER_LAST + timedelta(days=1),
    )


def test_update_times_answer_is_identical_with_and_without_collection_activity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system()
    system.binding.validated_at = NOW - timedelta(hours=1)
    system.binding.validated_credential_revision = system.account.credential_revision
    system.binding.health = BindingHealth.HEALTHY
    system.binding.save(update_fields=("validated_at", "validated_credential_revision", "health"))
    with transaction.atomic():
        region = Region.objects.select_for_update().get(pk=system.region.pk)
        set_review_status(region, RegionStatus.APPROVED, binding=system.binding)
    system.region = region
    facts = enroll_reminder(system, monkeypatch)
    schedule_for(system)
    issue(facts, TODAY, LATE_UPDATE - timedelta(days=1), 50)
    issue(facts, TOMORROW, LATE_UPDATE - timedelta(days=1), 60)
    viewer = User.objects.create(username="viewer")
    Membership.objects.create(tenant=system.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    clients = [client_for(actor) for actor in (system.member, viewer)]
    moments = (MIDNIGHT + timedelta(minutes=30), AFTER_FIRST, AFTER_LAST)

    before = [read(system, client, now, monkeypatch)[0] for client in clients for now in moments]
    add_collection_activity(system)
    after = [read(system, client, now, monkeypatch)[0] for client in clients for now in moments]

    assert after == before


@pytest.mark.parametrize(
    ("arrangement", "state", "reason", "next_update"),
    [
        ("pending", "waiting_for_approval", "not_approved", None),
        ("suspended", "paused", "not_approved", None),
        ("previous-revision", "paused", "not_approved", None),
        ("disabled", "paused", "schedule_disabled", None),
        ("unenrolled", "paused", "not_approved", None),
        ("enabled", "collecting", None, LATE_UPDATE),
    ],
)
def test_update_state_and_next_time_follow_the_plant_and_schedule(
    monkeypatch: pytest.MonkeyPatch,
    arrangement: str,
    state: str,
    reason: str | None,
    next_update: datetime | None,
) -> None:
    if arrangement == "unenrolled":
        system, plant = make_plant(monkeypatch)
        assert not PlantMethodFacts.objects.filter(plant=plant).exists()
    else:
        system = make_system(approved=arrangement != "pending")
    schedule = schedule_for(system)
    region = Region.objects.filter(pk=system.region.pk)
    if arrangement == "suspended":
        region.update(status="suspended")
    elif arrangement == "previous-revision":
        region.update(revision=F("revision") + 1)
    elif arrangement == "disabled":
        schedule.enabled = False
        schedule.save(update_fields=("enabled",))
    elif arrangement == "enabled":
        enroll_reminder(system, monkeypatch)

    client = client_for(system.member)
    _, payload = read(system, client, AFTER_FIRST, monkeypatch)

    assert (payload["state"], payload["inactive_reason"]) == (state, reason)
    assert (
        datetime.fromisoformat(payload["next_collection_at"])
        if payload["next_collection_at"]
        else None
    ) == next_update
    assert payload["last_success_at"] is None
    if arrangement == "enabled":
        _, later = read(system, client, AFTER_LAST, monkeypatch)
        assert datetime.fromisoformat(later["next_collection_at"]) == EARLY_UPDATE + timedelta(
            days=1
        )
    assert set(payload) == SCHEDULE_KEYS


def test_last_update_is_the_newest_visible_issue_for_any_day(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, _, facts = method_email
    schedule_for(system)
    client = client_for(system.member)
    issue(facts, TODAY, EARLY_UPDATE - timedelta(days=1), 50)
    newest = issue(
        facts, TOMORROW + timedelta(days=1), EARLY_UPDATE, 60, delay=timedelta(minutes=2)
    )
    retrospective_slot = EARLY_UPDATE - timedelta(days=2)
    issue(
        facts,
        TODAY - timedelta(days=1),
        retrospective_slot,
        65,
        delay=LATE_UPDATE - retrospective_slot,
        origin=MethodIssueOrigin.RETROSPECTIVE,
    )
    issue(facts, TOMORROW, LATE_UPDATE, 70, status="too_few_members")
    issue(facts, TOMORROW, LATE_UPDATE + timedelta(minutes=5), 80, mode="free")
    issue(facts, TOMORROW, AFTER_LAST + timedelta(minutes=5), 90)
    other = submit_region(
        system.member,
        system.tenant.pk,
        name="Other site",
        latitude=40,
        longitude=28,
        timezone="Europe/Istanbul",
    )
    binding = configure_binding(
        system.admin,
        other.pk,
        provider_account_id=system.account.pk,
        site_id="other",
        capacity_kw=1,
        capacity_semantics_verified=True,
    )
    validate_binding(system.admin, binding.pk, FakeAdapter(), NOW - timedelta(hours=1))
    approve_region(system.admin, other.pk, binding.pk, NOW)
    other_facts = enroll_reminder(
        System(system.member, system.admin, system.tenant, other, system.account, binding),
        monkeypatch,
        name="Other plant",
    )
    issue(other_facts, TOMORROW, LATE_UPDATE, 100)

    _, payload = read(system, client, AFTER_LAST, monkeypatch)

    assert datetime.fromisoformat(payload["last_success_at"]) == newest.issued_at


def test_update_times_allow_three_times_with_a_quota_of_two() -> None:
    system = make_system(approved=True)
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=2)
    client = client_for(system.member)
    url = schedule_url(system)
    times = ["08:50", "09:50", "10:50"]

    current = client.get(url)
    saved = client.put(url, {"enabled": True, "times": times}, content_type="application/json")

    assert (current.status_code, current.json()["max_forecast_times"], saved.status_code) == (
        200,
        9,
        200,
    )
    assert saved.json()["times"] == times
    assert set(saved.json()) == SCHEDULE_KEYS


@pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
@pytest.mark.parametrize(
    ("language", "message"),
    [("en", "Choose at most 9 update times."), ("tr", "En fazla 9 güncelleme saati seçin.")],
)
def test_update_times_limit_is_nine_when_enabled_or_disabled(
    enabled: bool, language: str, message: str
) -> None:
    system = make_system(approved=True)
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=2)

    with translation.override(language), pytest.raises(ValidationError) as caught:
        configure_schedule(
            system.member,
            system.tenant.pk,
            system.region.pk,
            enabled=enabled,
            times=[f"{hour:02d}:00" for hour in range(10)],
            now=NOW,
        )

    assert caught.value.messages == [message]
