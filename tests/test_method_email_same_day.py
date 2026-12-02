from datetime import UTC, datetime, timedelta
from typing import Literal

import httpx
import pytest
from django.conf import LazySettings
from django.core import mail
from django.utils import timezone

from pyracast.forecast_method.contract import Member
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts import runtime
from pyracast.method_forecasts.assemble import daylight_starts, hours_on
from pyracast.method_forecasts.gate import gate_run, target_candidates
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.preparation import prepare_delivery
from pyracast.plants.models import (
    MethodIssue,
    MountingType,
    Plant,
    PlantConfiguration,
    PlantMethodFacts,
)
from tests.support.domain import System
from tests.support.hosted_weather import recorded_history
from tests.support.method_email import TODAY, TOMORROW, UPDATE_LEAD, issue, morning_sends
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.method_issues import (
    fake_version,
    pending_slot,
    recorded_access,
    weather_transport,
)
from tests.support.notifications import attached_sheet

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)


@pytest.mark.parametrize("edition", [0, 1], ids=["early", "late"])
@pytest.mark.parametrize("same_day", ["issued", "failed", "missing"])
def test_the_email_uses_the_newest_available_today_and_anchors_its_kind_to_tomorrow(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    edition: int,
    same_day: Literal["issued", "failed", "missing"],
) -> None:
    system, _, original, facts = method_email
    first, second = morning_sends(system, original)
    send = (first, second)[edition]
    slot = send.scheduled_for - UPDATE_LEAD
    start, _ = local_day_bounds(TODAY, system.binding.timezone)
    cutoff = start + 7 * HOUR
    previous = issue(facts, TODAY, slot - DAY, 55, cutoff_at=cutoff)
    if edition:
        previous = issue(facts, TODAY, slot - HOUR, 60, cutoff_at=cutoff)
    if same_day == "issued":
        previous = issue(facts, TODAY, slot, 65, cutoff_at=cutoff)
    elif same_day == "failed":
        issue(facts, TODAY, slot, 65, status="method_error", cutoff_at=cutoff)
    tomorrow = issue(facts, TOMORROW, slot, 75)

    assert process_notification(send.pk, send.scheduled_for)

    send.refresh_from_db()
    assert (send.status, send.forecast_kind, send.method_issue_id) == (
        "sent",
        "current",
        tomorrow.pk,
    )
    assert send.prepared_message is not None
    rows = send.prepared_message["report_context"]["days"]
    assert [row["issue_id"] for row in rows] == [previous.pk, tomorrow.pk]
    (message,) = mail.outbox
    assert "Newer forecast data was not available." not in message.body


@pytest.mark.parametrize("edition", [0, 1], ids=["early", "late"])
@pytest.mark.parametrize("failure", ["provider", "budget"])
def test_the_email_waits_for_the_running_update_and_keeps_its_tomorrow_figure(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    edition: int,
    failure: Literal["provider", "budget"],
) -> None:
    system, plant, original, facts = method_email
    send = morning_sends(system, original)[edition]
    slot = send.scheduled_for - UPDATE_LEAD
    start, _ = local_day_bounds(TODAY, system.binding.timezone)
    previous = issue(
        facts, TODAY, slot - (HOUR if edition else DAY), 55, cutoff_at=start + 7 * HOUR
    )
    system.region.latitude = system.binding.latitude = 39.0
    system.region.longitude = system.binding.longitude = 35.0
    system.region.save(update_fields=("latitude", "longitude"))
    system.binding.save(update_fields=("latitude", "longitude"))
    configuration_id = plant.current_configuration_id
    assert configuration_id is not None
    PlantConfiguration.objects.filter(pk=configuration_id).update(
        mounting_type=MountingType.TRACKING
    )
    recorded_access(monkeypatch, settings)
    calls = fake_version(monkeypatch)
    member = Member.AIFS025
    gate = gate_run(member, slot)
    fallback = target_candidates(member, slot, TODAY)[1]
    site = runtime.plant_facts(system.region, facts).site
    daylight = min(daylight_starts(site, hours_on(TODAY, system.region.timezone)))
    observed: list[bool] = []

    def try_preparing() -> None:
        fresh = NotificationDelivery.objects.get(pk=send.pk)
        observed.append(prepare_delivery(fresh, send.scheduled_for + timedelta(minutes=1)))

    def provider(request: httpx.Request) -> httpx.Response:
        response = recorded_history(request)
        query = request.url.params
        run = datetime.fromisoformat(query["run"]).replace(tzinfo=UTC)
        if query["models"] == member.value:
            if run == fallback and failure == "provider":
                try_preparing()
                return httpx.Response(429)
            if run == gate:
                body = response.json()
                daylight_stamp = daylight + HOUR
                body["hourly"]["shortwave_radiation"][(daylight_stamp - run) // HOUR] = None
                return httpx.Response(200, json=body)
        return response

    remaining = iter((1.0, 89.0))

    def monotonic() -> float:
        if calls and failure == "budget":
            value = next(remaining, 100.0)
            if value == 100.0 and not observed:
                try_preparing()
            return value
        return 0.0

    weather_transport(monkeypatch, provider)
    now = send.scheduled_for - timedelta(minutes=2)
    monkeypatch.setattr(timezone, "now", lambda: now)
    runtime.deliver_method_issue(pending_slot(plant, slot).pk, monotonic=monotonic)

    tomorrow = MethodIssue.objects.get(plant=plant, slot_at=slot, target_date=TOMORROW)
    assert tomorrow.status == "issued"
    assert observed == [False]
    send.refresh_from_db()
    today = MethodIssue.objects.get(plant=plant, slot_at=slot, target_date=TODAY)
    assert today.status == "attempts_exhausted"
    assert process_notification(send.pk, send.available_at)
    send.refresh_from_db()
    assert (send.status, send.forecast_kind, send.method_issue_id) == (
        "sent",
        "current",
        tomorrow.pk,
    )
    assert send.prepared_message is not None
    first, second = send.prepared_message["report_context"]["days"]
    assert (first["issue_id"], second["issue_id"]) == (previous.pk, tomorrow.pk)
    assert tomorrow.payloads is not None
    assert second["normal"] == tomorrow.payloads["60"]
    (message,) = mail.outbox
    assert "Newer forecast data was not available." not in message.body
    sheet = attached_sheet(message)
    assert sheet["C10"].value == 110
    expected = tomorrow.payloads["60"]["daylight"]["energy_mwh"]
    assert sheet["C11"].value == pytest.approx(expected)
