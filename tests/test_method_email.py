from datetime import timedelta
from typing import Any, cast

import pytest
from django.core import mail
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.incidents.operations import save_incident
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.preparation import prepare_delivery
from pyracast.plants.models import ForecastSeries, Plant, PlantMethodFacts
from tests.support.console_records import meter_and_calibration
from tests.support.domain import System
from tests.support.method_email import TODAY, TOMORROW, issue, publish
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.notifications import SLOT, attached_sheet

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("export", [50, None])
def test_method_email_uses_issued_figures_and_only_applies_known_outage_limits(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    export: int | None,
) -> None:
    system, plant, delivery, facts = method_email
    _, calibration = meter_and_calibration(system, plant)
    assert calibration.factor == 0.5
    publish(system, plant, TODAY)
    today = issue(facts, TODAY, SLOT - timedelta(hours=24), 80)
    tomorrow = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 70)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=5))
    save_incident(
        system.member,
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Grid outage",
        notes="",
        starts_at=SLOT - timedelta(hours=1),
        ends_at=None,
        available_dc_mw=None,
        available_inverter_mw=None,
        available_export_mw=export,
    )

    with CaptureQueriesContext(connection) as queries:
        assert process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.snapshot_id is None
    assert all('"plants_calibrationrun"' not in query["sql"] for query in queries)
    assert delivery.prepared_message is not None
    context = delivery.prepared_message["report_context"]
    for row, source in zip(context["days"], (today, tomorrow), strict=True):
        assert source.payloads is not None
        assert row["normal"] == source.payloads["60"]
        assert row["issue_id"] == source.pk
        assert row["series"] == ForecastSeries.OPEN_BLEND_V2
        assert "report_intervals" not in row["normal"]
    message = mail.outbox[0]
    assert "Forecast data: 10 Nov 2026, 09:00 (UTC+3)" in message.body
    sheet = attached_sheet(message)
    if export is None:
        assert "The recorded outage is not included in this figure." in message.body
        assert "Enter the capacity still in service" in message.body
        assert sheet["C11"].value == 140
    else:
        assert "Includes the recorded outage. Without it: 140.00 MWh." in message.body
        assert sheet["C11"].value == 100
        assert sheet["D11"].value == 140


@pytest.mark.parametrize("method_today", [False, True])
def test_each_day_follows_its_published_series(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    method_today: bool,
) -> None:
    system, plant, delivery, facts = method_email
    solcast_index = int(method_today)
    with transaction.atomic():
        baseline = NotificationDelivery.objects.get(pk=delivery.pk)
        assert prepare_delivery(baseline, SLOT)
        assert baseline.prepared_message is not None
        existing_day = baseline.prepared_message["report_context"]["days"][solcast_index]
        transaction.set_rollback(True)
    publish(system, plant, TODAY if method_today else TOMORROW)
    if method_today:
        publish(system, plant, TOMORROW, ForecastSeries.SOLCAST, at=SLOT + timedelta(seconds=1))
    target = TODAY if method_today else TOMORROW
    source = issue(facts, target, SLOT - timedelta(days=1), 67)
    assert prepare_delivery(delivery, SLOT)
    assert delivery.prepared_message is not None
    days = delivery.prepared_message["report_context"]["days"]
    method, solcast = (days[0], days[1]) if method_today else (days[1], days[0])
    assert method.get("issue_id") == source.pk
    assert method["normal"]["energy_mwh"] == 134
    assert solcast["normal"] is not None
    assert solcast == existing_day
    assert "series" not in solcast
    assert delivery.prepared_message["report_context"]["collected_at"] == (
        delivery.snapshot.collected_at.isoformat()
        if delivery.snapshot
        else source.issued_at.isoformat()
    )


@pytest.mark.parametrize("today_available", [True, False])
def test_failed_and_free_issues_leave_method_days_missing(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    today_available: bool,
) -> None:
    system, plant, delivery, facts = method_email
    publish(system, plant, TODAY)
    issue(facts, TOMORROW, SLOT - timedelta(hours=2), 60, status="too_few_members")
    issue(facts, TOMORROW, SLOT - timedelta(hours=1), 70, mode="free")
    if today_available:
        issue(facts, TODAY, SLOT - timedelta(days=1), 80)
    assert process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.forecast_kind == "unavailable"
    assert delivery.snapshot_id is None
    assert delivery.prepared_message is not None
    context = cast(dict[str, Any], delivery.prepared_message["report_context"])
    assert context["days"][1]["issue_id"] is None
    assert context["days"][1]["normal"] is None
    assert context["collected_at"] is None
    assert "no forecast for" in mail.outbox[0].subject
    if today_available:
        assert "No forecast data for this day." in mail.outbox[0].body
        sheet = attached_sheet(mail.outbox[0])
        assert sheet["C11"].value is None
        assert "Wed 11 Nov 2026: no forecast data." in [cell.value for cell in sheet["A"]]
    else:
        assert "This email contains no figures." in mail.outbox[0].body
        assert not mail.outbox[0].attachments
