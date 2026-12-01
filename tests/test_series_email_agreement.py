import json
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.db.models import QuerySet
from django.test import Client
from django.utils import timezone

from pyracast.forecasts.models import CollectionSchedule
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.preparation import prepare_delivery
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants import issued_forecasts
from pyracast.plants.models import MethodIssue, Plant, PlantMethodFacts
from tests.support.domain import NOW, System
from tests.support.method_email import TOMORROW, issue, prepared_message, publish
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.method_email import stable_workbook as stable_workbook
from tests.support.notifications import SLOT
from tests.support.series_reads import SeriesReads, days_by_date, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


def hourly(rows: list[dict[str, Any]]) -> list[tuple[datetime, float]]:
    return [(datetime.fromisoformat(row["start"]), row["energy_mwh"]) for row in rows]


def test_forecast_email_and_forecast_read_show_the_same_hourly_issue_for_tomorrow(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    client: Client,
) -> None:
    system, plant, delivery, facts = method_email
    publish(system, plant, TOMORROW)
    selected = issue(facts, TOMORROW, SLOT - timedelta(hours=3), 20)
    bypassed = issue(facts, TOMORROW, SLOT - timedelta(hours=2), 30)
    shared = issued_forecasts._eligible_issues

    def eligible(plant_id: int, known_by: datetime) -> QuerySet[MethodIssue]:
        return shared(plant_id, known_by).exclude(pk=bypassed.pk)

    monkeypatch.setattr(issued_forecasts, "_eligible_issues", eligible)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)

    assert prepare_delivery(delivery, SLOT)
    assert delivery.prepared_message is not None
    email_day = delivery.prepared_message["report_context"]["days"][1]
    client.force_login(system.member)
    response = client.get(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/forecast/",
        {"date": TOMORROW.isoformat(), "resolution_minutes": "60"},
    )

    assert response.status_code == 200
    assert email_day["date"] == TOMORROW.isoformat()
    assert email_day["issue_id"] == selected.pk
    assert selected.payloads is not None
    expected = hourly(selected.payloads["60"]["intervals"])
    assert hourly(email_day["normal"]["intervals"]) == expected
    assert hourly(response.json()["result"]["intervals"]) == expected


def test_both_morning_emails_and_customer_reads_agree_on_the_issued_day(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    stable_workbook: None,
) -> None:
    system, plant = series_reads.system, series_reads.plant
    day = date(2026, 12, 2)
    offset = (day - local_day(0)).days
    zone = ZoneInfo(system.region.timezone)

    def clock(day_offset: int, hour: int, minute: int = 0) -> datetime:
        return datetime.combine(day + timedelta(days=day_offset), time(hour, minute), zone)

    schedule = configure_reminders(
        system.member,
        system.tenant.pk,
        system.region.pk,
        language="en",
        enabled=True,
        recipients=["operator@example.com"],
        times=["09:00", "10:00"],
        now=NOW,
    )
    CollectionSchedule.objects.create(
        region=system.region,
        times=["08:50", "09:50"],
        enabled=True,
        effective_from=NOW,
    )
    series_reads.snapshot(offset)
    series_reads.snapshot(offset + 1)
    series_reads.meter(offset)
    series_reads.issue(offset, issued_at=clock(-1, 8, 50))
    today = series_reads.issue(offset, issued_at=clock(-1, 9, 50))
    tomorrow = [series_reads.issue(offset + 1, issued_at=clock(0, hour, 50)) for hour in (8, 9)]
    sends = (clock(0, 9), clock(0, 10))
    enqueue_due(sends[-1])
    deliveries = [
        NotificationDelivery.objects.get(schedule=schedule, scheduled_for=send) for send in sends
    ]
    without_rows = [
        prepared_message(delivery.pk, send)
        for delivery, send in zip(deliveries, sends, strict=True)
    ]

    series_reads.publish(offset + 1, at=clock(-1, 15))
    publish(system, plant, date(2025, 1, 1), at=clock(-1, 18))
    monkeypatch.setattr(timezone, "now", lambda: sends[-1])
    assert today.payloads is not None
    expected = hourly(today.payloads["60"]["intervals"])
    forecast = series_reads.forecast(offset)
    assert hourly(forecast["result"]["intervals"]) == expected
    saved = days_by_date(series_reads)[day.isoformat()]
    assert [(datetime.fromisoformat(row["start"]), row["mwh"]) for row in saved["rows"]] == expected

    monkeypatch.setattr(timezone, "now", lambda: clock(1, 10))
    (comparison,) = series_reads.compare(offset, offset)
    assert comparison["issue"] == forecast["issue"]
    assert comparison["status"] == "matched"
    assert comparison["predicted_energy_mwh"] == today.payloads["60"]["daylight"]["energy_mwh"]
    assert comparison["error_mwh"] == (
        comparison["predicted_energy_mwh"] - comparison["measured_energy_mwh"]
    )

    with_rows = []
    for delivery, send, next_issue in zip(deliveries, sends, tomorrow, strict=True):
        payload = prepared_message(delivery.pk, send)
        with_rows.append(payload)
        first, second = json.loads(payload)["report_context"]["days"]
        assert first["issue_id"] == today.pk
        assert hourly(first["normal"]["intervals"]) == expected
        assert second["issue_id"] == next_issue.pk
        assert next_issue.payloads is not None
        assert hourly(second["normal"]["intervals"]) == hourly(
            next_issue.payloads["60"]["intervals"]
        )
    assert [
        json.loads(message)["report_context"]["days"][0].get("issue_id") for message in without_rows
    ] == [today.pk, today.pk]
    assert without_rows == with_rows
