from datetime import date, timedelta
from typing import Any, cast

import pytest
from django.core import mail
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.forecasts.models import CollectionSchedule
from pyracast.incidents.operations import save_incident
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.preparation import prepare_delivery
from pyracast.plants.models import ForecastSeries, Plant, PlantMethodFacts
from tests.support.console_records import meter_and_calibration
from tests.support.domain import NOW, System
from tests.support.method_email import TODAY, TOMORROW, UPDATE_LEAD, issue, morning_sends, publish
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


@pytest.mark.parametrize("edition_index", [0, 1])
def test_email_shows_both_days_from_the_latest_update(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    edition_index: int,
) -> None:
    system, _, delivery, facts = method_email
    selected = morning_sends(system, delivery)[edition_index]
    update = selected.scheduled_for - UPDATE_LEAD
    today = issue(facts, TODAY, update - timedelta(days=1), 55)
    tomorrow = issue(facts, TOMORROW, update, 75, delay=timedelta(minutes=2))
    assert process_notification(selected.pk, selected.scheduled_for)
    selected.refresh_from_db()
    assert selected.method_issue_id == tomorrow.pk
    assert selected.forecast_kind == "current"
    assert selected.prepared_message is not None
    rows = selected.prepared_message["report_context"]["days"]
    assert [row["issue_id"] for row in rows] == [today.pk, tomorrow.pk]
    (message,) = mail.outbox
    assert message.body.index("Tomorrow (") < message.body.index("Today (")
    assert "150.00 MWh" in message.body
    assert "110.00 MWh" in message.body
    assert (
        f"Forecast data: 10 Nov 2026, {('08:52', '09:52')[edition_index]} (UTC+3)" in message.body
    )
    assert "Newer forecast data was not available." not in message.body
    sheet = attached_sheet(message)
    assert (sheet["C10"].value, sheet["C11"].value) == (110, 150)


@pytest.mark.parametrize("earlier", [timedelta(hours=1), timedelta(days=1)])
def test_email_marks_an_earlier_issue_as_saved(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    earlier: timedelta,
) -> None:
    system, _, delivery, facts = method_email
    morning_sends(system, delivery)
    selected = issue(facts, TOMORROW, SLOT - UPDATE_LEAD - earlier, 75)
    assert process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.method_issue_id == selected.pk
    assert_stale_message(delivery)


def assert_stale_message(delivery: NotificationDelivery) -> None:
    (message,) = mail.outbox
    stale = "Newer forecast data was not available."
    assert stale in message.body
    assert delivery.prepared_message is not None
    assert stale in delivery.prepared_message["html"]
    assert stale in [cell.value for cell in attached_sheet(message)["A"]]
    assert delivery.forecast_kind == "saved_complete"
    assert "150.00 MWh" in message.body


def test_email_marks_an_issue_as_saved_when_update_times_are_disabled(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    system, _, delivery, facts = method_email
    CollectionSchedule.objects.create(
        region=system.region, times=["09:50"], enabled=False, effective_from=NOW
    )
    selected = issue(facts, TOMORROW, SLOT - UPDATE_LEAD, 75)
    assert process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert_stale_message(delivery)
    assert delivery.method_issue_id == selected.pk


@pytest.mark.parametrize("missing", [TODAY, TOMORROW], ids=["today", "tomorrow"])
def test_email_shows_the_figure_and_names_the_missing_day(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts], missing: date
) -> None:
    system, _, delivery, facts = method_email
    morning_sends(system, delivery)
    present = TOMORROW if missing == TODAY else TODAY
    update = SLOT - UPDATE_LEAD - (timedelta(days=1) if present == TODAY else timedelta())
    selected = issue(facts, present, update, 75)
    assert process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    (message,) = mail.outbox
    subject = "no forecast for" if missing == TOMORROW else ": forecast for"
    assert subject in message.subject
    assert message.body.count("No forecast data for this day.") == 1
    assert "150.00 MWh" in message.body
    sheet = attached_sheet(message)
    assert [sheet["C11"].value, sheet["C10"].value] == (
        [None, 150] if missing == TOMORROW else [150, None]
    )
    assert f"{('Wed 11' if missing == TOMORROW else 'Tue 10')} Nov 2026: no forecast data." in [
        cell.value for cell in sheet["A"]
    ]
    assert delivery.forecast_kind == ("unavailable" if missing == TOMORROW else "current")
    assert delivery.method_issue_id == (None if missing == TOMORROW else selected.pk)


def test_email_without_either_day_has_no_figures_or_workbook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support.notification_report_data import report_delivery

    _, _, delivery = report_delivery(monkeypatch, with_snapshot=False)
    assert process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    (message,) = mail.outbox
    assert "This email contains no figures." in message.body
    assert not message.attachments
    assert delivery.forecast_kind == "unavailable"
