from datetime import timedelta
from uuid import uuid4

import pytest
from django.urls import reverse
from django.utils import timezone

from pyracast.forecasts.models import DispatcherPhase
from pyracast.metering.models import EpiasCollectionJob
from pyracast.metering.official_schedules import OfficialScheduleUnitInput
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.scheduler import PREPARATION_GRACE
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.dispatcher import record_dispatch_phase
from pyracast.plants.approval import ReviewDecision, decide_review
from pyracast.platform_admin.read_models import (
    operations_context,
    plant_list_context,
    recent_work_context,
)
from tests.support.api import verified_admin
from tests.support.delivery_health import NOW, recent_forecast, weather_issue
from tests.support.domain import make_system
from tests.support.metering import connected
from tests.support.method_issues import enroll, neutral_plant
from tests.support.official_schedule import stored_snapshot, verified_schedule
from tests.support.weather_loads import (
    ANNUAL_FLOOR,
    AS_OF,
    HOUR,
    TODAY,
    WeatherScenario,
    complete_horizon,
    history_load,
    history_rows,
    seed_held,
)
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)


def test_historical_health_reasons_are_visible_and_link_to_the_matching_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant, _ = connected(monkeypatch)
    recent_forecast(system)
    for phase in DispatcherPhase.values:
        record_dispatch_phase(phase, NOW)
    EpiasCollectionJob.objects.update(status="succeeded")
    failed = EpiasCollectionJob.objects.first()
    assert failed is not None
    failed.status = "failed"
    failed.scheduled_for = NOW - timedelta(hours=2)
    failed.last_error = "epias_provider_failure"
    failed.save()
    for index in range(22):
        EpiasCollectionJob.objects.create(
            connection=failed.connection,
            plant=plant,
            configuration=failed.configuration,
            connection_revision=failed.connection_revision,
            provider_plant=failed.provider_plant,
            target_date=failed.target_date,
            scheduled_for=NOW - timedelta(seconds=index),
            available_at=NOW,
            status="succeeded",
        )
    schedule = ReminderSchedule.objects.create(region=system.region, effective_from=NOW)
    delivery = NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.binding.region_revision,
        scheduled_for=NOW,
        preparation_deadline=NOW + PREPARATION_GRACE,
        available_at=NOW,
        status="sent",
        forecast_kind="saved_partial",
        forecast_complete=False,
        prepared_at=NOW,
    )
    client, _ = verified_admin()
    overview = client.get("/admin/")
    summary = overview.context["health_summary"]
    assert summary.tone == "review"
    assert {check.key for check in summary.checks} == {"failed_metering", "partial_forecasts"}
    assert overview.context["health"].healthy is False
    text = overview.content.decode()
    assert "Recent outcomes need review" in text
    assert "Failed production collection" in text
    assert "Forecast emails prepared with partial forecasts" in text
    assert "Scheduled in the last 24 hours" in text
    for check in summary.checks:
        assert check.action_url in text
        response = client.get(check.action_url)
        assert response.status_code == 200
        assert response.context["health_filter"].key == check.key
    filtered = client.get("/admin/operations/?issue=failed_metering")
    assert [row["id"] for row in filtered.context["metering"]] == [failed.pk]
    assert filtered.context["show_metering"] is True
    assert filtered.context["show_deliveries"] is False
    assert "Epias provider failure" in filtered.content.decode()
    assert f"/admin/plants/{system.region.pk}/#epias-title" in filtered.content.decode()
    assert failed.pk not in [row["id"] for row in operations_context()["metering"]]
    email_view = client.get("/admin/operations/?issue=partial_forecasts")
    assert [row["id"] for row in email_view.context["deliveries"]] == [delivery.pk]
    assert "Partial forecast" in email_view.content.decode()
    assert email_view.context["show_collections"] is False
    assert client.get("/admin/operations/?issue=unknown").context["health_filter"] is None
    assert operations_context("dispatch")["health_filter"] is None


def test_health_filter_lists_only_affected_plants_and_preserves_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, _, _ = connected(monkeypatch)
    recent_forecast(system)
    system.account.authentication_failed_revision = system.account.credential_revision
    system.account.save(update_fields=["authentication_failed_revision"])
    client, _ = verified_admin()
    page = client.get("/admin/plants/?issue=blocked_provider_credentials")
    assert [plant.id for plant in page.context["plants"]] == [system.region.pk]
    assert page.context["health_filter"].key == "blocked_provider_credentials"
    assert 'name="issue" value="blocked_provider_credentials"' in page.content.decode()
    assert "issue=blocked_provider_credentials" in page.context["pagination_query"]
    assert (
        plant_list_context("no matching plant", "", "1", "blocked_provider_credentials")["plants"]
        == []
    )
    assert plant_list_context("", "", "1", "unknown")["health_filter"] is None
    record_dispatch_phase("notifications", NOW, "OperationalError")
    view = operations_context("dispatch")
    assert view["show_dispatch"] is True
    assert view["show_collections"] is False


@pytest.mark.parametrize(
    ("language", "label", "help_text", "reason"),
    [
        (
            "en",
            "Weather data key refused",
            "Forecast updates continue from the weather data already stored. "
            "Ask the deployment operator to replace the weather data key.",
            "The weather data key was refused at the latest update.",
        ),
        (
            "tr",
            "Hava verisi anahtar\u0131 reddedildi",
            "Tahmin güncellemeleri kay\u0131tl\u0131 hava verisiyle sürüyor. "
            "Hava verisi anahtar\u0131n\u0131 sistem sorumlusu değiştirmelidir.",
            "Hava verisi anahtar\u0131 son güncellemede reddedildi.",
        ),
    ],
)
def test_weather_key_alarm_links_to_the_affected_plant(
    monkeypatch: pytest.MonkeyPatch, language: str, label: str, help_text: str, reason: str
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=NOW - timedelta(days=4))
    recent_forecast(system)
    weather_issue(plant, facts, NOW, refused=True)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    client, _ = verified_admin()
    url = "/admin/plants/?issue=weather_key_refused"

    overview = client.get("/admin/", headers={"Accept-Language": language})
    assert overview.context["health"].counts["weather_key_refused"] == 1
    page = overview.content.decode()
    assert label in page
    assert help_text in page
    assert url in page
    filtered = client.get(url, headers={"Accept-Language": language})
    assert [row.id for row in filtered.context["plants"]] == [system.region.pk]
    assert reason in filtered.content.decode()


def test_metering_periods_publication_waits_and_email_content_are_distinct(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, _, _ = connected(monkeypatch)
    job = EpiasCollectionJob.objects.first()
    assert job is not None
    job.source_kind = "settlement_injection"
    job.period_end_day = job.target_date + timedelta(days=29)
    job.status = "awaiting_publication"
    job.last_error = "unpublished_data"
    job.scheduled_for = NOW + timedelta(seconds=1)
    job.save()
    context = recent_work_context(region_id=system.region.pk, limit=50)
    row = next(row for row in context["metering"] if row["id"] == job.pk)
    assert row["status_label"] == "Waiting for provider publication"
    assert row["source_label"] == "Settlement production"
    assert row["period_end_day"] == job.period_end_day
    assert row["error_label"] == ""
    job.refresh_from_db()
    assert job.last_error == "unpublished_data"
    schedule = ReminderSchedule.objects.create(region=system.region, effective_from=NOW)
    NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.binding.region_revision,
        scheduled_for=NOW,
        preparation_deadline=NOW + PREPARATION_GRACE,
        available_at=NOW,
        forecast_kind="unavailable",
        prepared_at=NOW,
    )
    assert recent_work_context()["deliveries"][0]["forecast_status"] == "Forecast unavailable"
    client, _ = verified_admin()
    response = client.get("/admin/operations/")
    assert response.status_code == 200
    assert "Waiting for provider publication" in response.content.decode()


def test_a_weather_stop_links_only_affected_plants_to_the_preparation_panel(
    weather: WeatherScenario,
) -> None:
    page = weather.client.get("/admin/")
    assert "weather_history_stopped" in page.context["health"].counts
    local = weather.plant("Stopped tracking plant")
    new = weather.plant("New tracking plant", longitude=35.10)
    idle = weather.plant("Tracking plant without work", longitude=35.20)
    for plant in (local, new):
        weather.connect(plant)
    history_load(local, "stopped", calls=3, failures=6, stop_reason="provider_unavailable")
    history_load(new, "queued")
    plan = verified_schedule(
        make_system(),
        TODAY - timedelta(days=1),
        AS_OF,
        name="Plant awaiting plan confirmation",
        site_id="awaiting-plan-confirmation",
        latitude=38,
        provider_plant_id=788,
        plant_eic="40W000000000788C",
        unit=OfficialScheduleUnitInput(31, 843, "40W000000000843U"),
    )
    stored_snapshot(plan, TODAY, AS_OF)

    before = delivery_health(AS_OF)
    assert before.alarms["weather_history_stopped"] == 1
    issue = "/admin/plants/?issue=weather_history_stopped"
    overview = weather.client.get("/admin/")
    assert "Weather history stopped" in overview.content.decode()
    assert "Open the plant and choose Retry." in overview.content.decode()
    assert issue in overview.content.decode()
    assert "Plant schedule (KGÜP)" in overview.content.decode()
    assert "Confirm basis" in overview.content.decode()
    plan_url = reverse("admin:workspace_official_schedules", args=(plan.plant.region_id,))
    assert f'href="{plan_url}#basis-title"' in overview.content.decode()
    filtered = weather.client.get(issue)
    assert [plant.id for plant in filtered.context["plants"]] == [local.region_id]
    assert "Stopped: The weather service is not responding" in filtered.content.decode()
    assert f'href="/admin/plants/{local.region_id}/#weather-history"' in filtered.content.decode()

    history_rows("WeatherHistoryHold").update_or_create(pk=1, defaults={"access_refused": True})
    held = weather.client.get(issue, headers={"Accept-Language": "tr"})
    assert delivery_health(AS_OF).alarms["weather_history_stopped"] == 2
    assert {plant.id for plant in held.context["plants"]} == {local.region_id, new.region_id}
    assert held.content.decode().count("Durdu: Hava servisi erişimi reddetti") == 2
    assert f'href="/admin/plants/{new.region_id}/#weather-history"' in held.content.decode()
    assert idle.region_id not in {plant.id for plant in held.context["plants"]}
    assert 'id="weather-history"' in weather.page(new, "tr")


def test_load_limit_count_and_filtered_plants_match_when_both_caps_bind(
    weather: WeatherScenario,
) -> None:
    assert "weather_history_load_limit" in delivery_health(AS_OF).counts
    both = weather.plant("Both limits")
    month_only = weather.plant("Monthly limit only", longitude=35.10)
    inactive = weather.plant("Suspended plant", longitude=35.20)
    recent = TODAY - timedelta(days=1)
    complete = weather.plant("Plant with complete weather", longitude=35.30, first=recent)
    for plant in (both, month_only, inactive, complete):
        weather.connect(plant)
    history_load(both, "limit", calls=2)
    history_load(month_only, "limit", calls=1)
    history_load(inactive, "limit", calls=2)
    keys = complete_horizon(recent)
    history_load(complete, "limit", calls=2, planned=len(keys), first_day=recent)
    seed_held(complete, keys, fetched_at=AS_OF - HOUR)
    decide_review(weather.admin, inactive.region_id, ReviewDecision.SUSPEND, reason="Paused")
    weather.limits(2, 3)
    history_rows("WeatherHistoryAllowance").update_or_create(
        month=TODAY.replace(day=1), defaults={"calls": 3}
    )
    key = "weather_history_load_limit"
    url = f"/admin/plants/?issue={key}"
    overview = weather.client.get("/admin/")
    assert overview.context["health"].counts[key] == 1
    assert overview.context["health"].alarms.get(key) is None
    assert "Weather history at load limit" in overview.content.decode()
    assert "Open the plant to review the load limit." in overview.content.decode()
    assert url in overview.content.decode()
    filtered = weather.client.get(url)
    assert [plant.id for plant in filtered.context["plants"]] == [both.region_id]
    assert f'href="/admin/plants/{both.region_id}/#weather-history"' in filtered.content.decode()
    panel = weather.page(both)
    assert 'href="/admin/settings/#weather-history"' in panel
    assert "Load limit reached" in panel
    assert "Monthly limit reached" not in panel
    assert 'value="retry_weather_history"' not in panel
    month_panel = weather.page(month_only, "tr")
    assert "Ayl\u0131k s\u0131n\u0131ra ulaş\u0131ld\u0131" in month_panel
    assert "Oca" in month_panel
    assert "S\u0131n\u0131rlar\u0131 gör" in month_panel

    weather.limits(3, 3)
    assert delivery_health(AS_OF).counts[key] == 0
    assert weather.client.get(url).context["plants"] == []
    assert "Monthly limit reached" in weather.page(both)


@pytest.mark.parametrize(
    ("state", "label"),
    [
        ("queued", "Queued"),
        ("loading", "Loading"),
        ("retry", "Next attempt:"),
        ("waiting", "Waiting for production data"),
        ("ready", "Ready"),
        ("not-needed", "Not needed"),
        ("request_refused", "Stopped: The weather service refused the requests"),
        ("unreadable_response", "Stopped: The response could not be read"),
    ],
)
def test_plant_preparation_distinguishes_weather_history_states(
    weather: WeatherScenario, state: str, label: str
) -> None:
    plant = weather.plant(mounting="fixed" if state == "not-needed" else "tracking")
    page = weather.page(plant)
    assert 'id="weather-history"' in page
    if state != "not-needed":
        link = weather.connect(plant)
        if state == "waiting":
            EpiasCollectionJob.objects.filter(connection=link).delete()
        elif state == "ready":
            seed_held(plant, complete_horizon(ANNUAL_FLOOR), fetched_at=AS_OF - HOUR)
        elif state == "retry":
            history_load(plant, "queued", calls=2, next_attempt_at=AS_OF + HOUR)
        elif state == "loading":
            history_load(
                plant, "loading", lease_token=uuid4(), lease_expires_at=AS_OF + HOUR, attempts=1
            )
        elif label.startswith("Stopped:"):
            history_load(plant, "stopped", calls=1, stop_reason=state)
        else:
            history_load(plant, "queued")
    rendered = weather.page(plant)
    assert "Preparation" in rendered
    assert "Weather history" in rendered
    assert label in rendered
    if state == "retry":
        assert "09:00" in rendered or "12:00" in rendered
    assert ('value="retry_weather_history"' in rendered) == label.startswith("Stopped:")


def test_weather_history_counts_the_window_and_lets_held_data_win_over_absence(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant()
    weather.connect(plant)
    assert 'id="weather-history"' in weather.page(plant)
    keys = sorted(
        (key for key in complete_horizon(ANNUAL_FLOOR) if key.kind == "single_run"),
        key=lambda key: (key.first_hour, key.model),
    )
    for key in keys[:3]:
        history_rows("HostedRunAbsence").create(
            latitude=plant.region.latitude,
            longitude=plant.region.longitude,
            mode="paid",
            model=key.model,
            kind=key.kind,
            first_hour=key.first_hour,
            recorded_at=AS_OF - HOUR,
        )
    seed_held(plant, keys[:1], fetched_at=AS_OF - HOUR)
    history_load(plant, "queued", planned=6, calls=2)
    page = weather.page(plant)
    assert "1 of 1,984 records ready · 2 calls in this load" in page
    assert "2 records unavailable" in page


@pytest.mark.parametrize(
    ("language", "preparation", "background"),
    [
        ("en", "Plant preparation", "Background work"),
        ("tr", "Santral haz\u0131rl\u0131ğ\u0131", "Arka plan işleri"),
    ],
)
def test_dispatcher_records_name_both_preparation_and_background_work(
    weather: WeatherScenario, language: str, preparation: str, background: str
) -> None:
    assert {"reconcile", "background"} <= set(DispatcherPhase.values)
    for phase in ("reconcile", "background"):
        record_dispatch_phase(phase, AS_OF)
    records = weather.client.get(
        reverse("admin:forecasts_dispatcherstatus_changelist"),
        headers={"Accept-Language": language},
    )
    assert records.status_code == 200
    assert preparation in records.content.decode()
    assert background in records.content.decode()
