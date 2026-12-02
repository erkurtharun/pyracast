import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Literal, TypedDict
from zoneinfo import ZoneInfo

import pytest
from django.test import Client

from pyracast.forecasts.models import CollectionJob, CollectionSchedule
from pyracast.forecasts.timing import latest_forecast_slot
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.reminder_slot import update_slot
from pyracast.regions.models import Region
from tests.support.domain import NOW, make_system
from tests.support.notifications import reminder_schedule_payload

ZONE = ZoneInfo("Europe/Istanbul")
DAY = date(2026, 11, 12)


class ClockCase(TypedDict):
    send: str
    updates: list[str]
    day: Literal["same", "previous", "none"]
    clock: str | None


def cases() -> list[ClockCase]:
    path = Path(__file__).resolve().parents[1] / "web/tests/support/email-update-cases.json"
    rows: list[ClockCase] = json.loads(path.read_text(encoding="utf-8"))
    return rows


def at(clock: str, day: date = DAY) -> datetime:
    return datetime.combine(day, time.fromisoformat(clock), ZONE)


@pytest.mark.parametrize("case", cases())
def test_email_update_clock_matches_the_daily_rule(case: ClockCase) -> None:
    expected = None
    if case["clock"] is not None:
        day = DAY - timedelta(days=1) if case["day"] == "previous" else DAY
        expected = at(case["clock"], day)
    assert (
        latest_forecast_slot(
            at(case["send"]), ZONE.key, case["updates"], at("00:00", DAY - timedelta(days=2))
        )
        == expected
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        ("default", {"times": ["16:00"], "editable": True}),
        ("saved", {"times": ["08:50", "09:50"], "editable": True}),
        ("disabled", {"times": [], "editable": True}),
        ("no_quota", {"times": [], "editable": False}),
        ("no_approval_job", {"times": [], "editable": False}),
        ("limited_quota", {"times": ["08:50"], "editable": True}),
        ("pending", None),
        ("revised", None),
        ("provider_disabled", {"times": ["16:00"], "editable": True}),
    ],
)
def test_settings_show_update_times_in_force_to_both_workspace_roles(
    condition: str, expected: dict[str, list[str] | bool] | None
) -> None:
    system = make_system(approved=condition != "pending")
    if condition in {"saved", "disabled", "limited_quota"}:
        CollectionSchedule.objects.create(
            region=system.region,
            enabled=condition != "disabled",
            times=["08:50", "09:50"],
            effective_from=NOW,
        )
    if condition in {"no_quota", "limited_quota"}:
        system.account.daily_quota = 1 if condition == "no_quota" else 2
        system.account.save(update_fields=["daily_quota"])
    if condition == "no_approval_job":
        CollectionJob.objects.filter(binding=system.binding).delete()
    if condition == "revised":
        Region.objects.filter(pk=system.region.pk).update(
            revision=system.binding.region_revision + 1
        )
    if condition == "provider_disabled":
        system.account.enabled = False
        system.account.save(update_fields=["enabled"])

    schedule = ReminderSchedule(region=Region.objects.get(pk=system.region.pk))
    for administrator in (True, False):
        assert (
            reminder_schedule_payload(schedule, NOW, administrator=administrator)[
                "forecast_updates"
            ]
            == expected
        )


@pytest.mark.django_db(transaction=True)
def test_preview_also_shows_update_times_in_force() -> None:
    system = make_system(approved=True)
    client = Client()
    client.force_login(system.member)
    response = client.post(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/preview/",
        {
            "enabled": True,
            "include_workspace_members": False,
            "language": "en",
            "recipients": ["forecast@example.com"],
            "times": ["09:00"],
            "expected_revision": 0,
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.json()
    assert response.json()["forecast_updates"] == {"times": ["16:00"], "editable": True}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("updates", "clock"), [(["08:50", "09:50"], "08:50"), (["09:00"], "09:00")]
)
def test_email_selects_the_latest_update_at_or_before_the_send(
    updates: list[str], clock: str
) -> None:
    system = make_system(approved=True)
    CollectionSchedule.objects.create(
        region=system.region, enabled=True, times=updates, effective_from=NOW
    )
    delivery = NotificationDelivery(binding=system.binding, scheduled_for=at("09:00"))
    assert update_slot(delivery) == at(clock)
