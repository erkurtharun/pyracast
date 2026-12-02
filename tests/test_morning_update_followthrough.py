from datetime import UTC, date, datetime, timedelta

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.models import UserLanguagePreference
from pyracast.forecasts.models import CollectionJob, CollectionSchedule, DispatcherPhase
from pyracast.metering.jobs import _current, claim_epias_job
from pyracast.metering.models import EpiasCollectionJob
from pyracast.metering.scheduler import enqueue_connection
from pyracast.method_forecasts import runtime
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob
from pyracast.method_forecasts.retrospective import Slot, computable_period, requested_slots
from pyracast.method_forecasts.retrospective_throttle import in_update_window
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.dispatcher import record_dispatch_phase
from pyracast.plants.models import MethodIssueOrigin, Plant, PlantMethodFacts
from pyracast.regions.models import Region
from pyracast.regions.operations import request_location_change
from tests.support.api import verified_admin
from tests.support.delivery_health import answering_broker, recent_forecast, weather_issue
from tests.support.domain import System
from tests.support.metering import NEXT_NIGHT, connect, connected
from tests.support.method_issues import enroll, neutral_plant, pending_slot
from tests.support.retrospective import held_issue, held_run
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

REFERENCE = datetime(2026, 12, 3, 5, 40, tzinfo=UTC)
DAY = date(2026, 12, 3)
TOMORROW = date(2026, 12, 4)
DUE = REFERENCE + timedelta(minutes=20)
NEXT_MORNING = REFERENCE + timedelta(days=1)


def schedule(system: System, clocks: list[str], *, enabled: bool = True) -> None:
    CollectionSchedule.objects.create(
        region=system.region, times=clocks, enabled=enabled, effective_from=REFERENCE
    )


@pytest.mark.parametrize("variant", ["on", "off", "different", "absent"])
def test_past_days_offer_the_morning_time_independently_of_the_saved_schedule(
    monkeypatch: pytest.MonkeyPatch, variant: str
) -> None:
    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=4))
    if variant != "absent":
        schedule(
            system,
            ["11:35"] if variant == "different" else ["08:50", "09:50"],
            enabled=variant != "off",
        )
    plant.refresh_from_db()

    period = computable_period(plant, REFERENCE)

    assert (None if period is None else period.times) == ("08:40",)


@pytest.fixture
def historical_plant(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[System, Plant, PlantMethodFacts]:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE)
    schedule(system, ["08:50", "09:50"])
    plant.refresh_from_db()
    return system, plant, facts


def test_a_past_day_uses_the_previous_morning_utc_reference(
    historical_plant: tuple[System, Plant, PlantMethodFacts],
) -> None:
    _, plant, _ = historical_plant
    assert requested_slots(plant, DAY, DAY, ("08:40",), NEXT_MORNING) == (
        Slot(DAY, datetime(2026, 12, 2, 5, 40, tzinfo=UTC)),
    )


def test_a_past_day_rejects_an_old_schedule_time(
    historical_plant: tuple[System, Plant, PlantMethodFacts],
) -> None:
    from pyracast.errors import DomainError, ErrorCode

    _, plant, _ = historical_plant
    with pytest.raises(DomainError) as error:
        requested_slots(plant, DAY, DAY, ("09:50",), NEXT_MORNING)
    assert (error.value.code, error.value.field) == (ErrorCode.INVALID_REQUEST, "times")


def test_an_open_past_day_request_keeps_its_stored_reference(
    historical_plant: tuple[System, Plant, PlantMethodFacts], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
    from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit

    system, plant, facts = historical_plant
    at = NEXT_MORNING.replace(hour=10)
    slot = datetime(2026, 12, 2, 6, 50, tzinfo=UTC)
    request = RetrospectiveRequest.objects.create(
        plant=plant,
        facts=facts,
        actor=system.admin,
        first_day=DAY,
        last_day=DAY,
        times=["09:50"],
        created_at=at,
    )
    unit = RetrospectiveUnit.objects.create(
        request=request,
        target_date=DAY,
        slot_at=slot,
        available_at=at,
    )
    held_issue(facts, day=DAY, slot=slot, issued_at=at)
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    monkeypatch.setattr(timezone, "now", lambda: at)

    deliver_retrospective_unit(unit.pk)

    unit.refresh_from_db()
    request.refresh_from_db()
    assert (request.status, request.times, unit.outcome, unit.slot_at) == (
        "finished",
        ["09:50"],
        "already_there",
        slot,
    )


@pytest.mark.parametrize(
    ("offset", "protected"),
    [(-601, False), (-600, True), (1800, True), (1801, False), (2700, False)],
)
def test_the_morning_quiet_window_applies_even_without_plants(offset: int, protected: bool) -> None:
    assert in_update_window(REFERENCE + timedelta(seconds=offset)) is protected


def test_a_customer_time_does_not_open_a_quiet_window(monkeypatch: pytest.MonkeyPatch) -> None:
    system, _ = neutral_plant(monkeypatch)
    schedule(system, ["11:35"])
    assert not in_update_window(REFERENCE.replace(hour=8, minute=35))


@pytest.mark.parametrize("initial", [False, True])
def test_a_paused_forecast_schedule_does_not_stop_the_nightly_meter(
    monkeypatch: pytest.MonkeyPatch,
    initial: bool,
) -> None:
    system, _, meter = connected(monkeypatch)
    schedule(system, ["08:50"], enabled=False)
    if initial:
        type(meter).objects.filter(pk=meter.pk).update(updated_at=NEXT_NIGHT)
        meter.updated_at = NEXT_NIGHT
    ids = enqueue_connection(meter, NEXT_NIGHT, initial=initial)
    assert ids
    job = EpiasCollectionJob.objects.get(
        pk__in=ids, target_date=NEXT_NIGHT.date() - timedelta(days=1)
    )
    assert job.retry_until == NEXT_NIGHT + timedelta(hours=6)


def test_a_paused_forecast_schedule_does_not_supersede_a_nightly_meter_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, meter = connected(monkeypatch)
    ids = enqueue_connection(meter, NEXT_NIGHT)
    job = EpiasCollectionJob.objects.get(
        pk__in=ids, target_date=NEXT_NIGHT.date() - timedelta(days=1)
    )
    schedule(system, ["08:50"], enabled=False)
    assert claim_epias_job(job.pk, NEXT_NIGHT) is not None


@pytest.mark.parametrize(
    ("zone", "revision"),
    [
        ("Europe/Istanbul", False),
        ("Europe/Berlin", False),
        ("Asia/Dubai", False),
        ("Asia/Kolkata", False),
        ("UTC", False),
        ("Europe/Berlin", True),
    ],
)
def test_enrolment_requires_a_qualified_zone_for_each_revision(
    monkeypatch: pytest.MonkeyPatch, zone: str, revision: bool
) -> None:
    system, plant = neutral_plant(monkeypatch)
    if revision:
        enroll(system, plant, monkeypatch)
    Region.objects.filter(pk=system.region.pk).update(timezone=zone)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
    args = (
        "--username",
        system.admin.username,
        "--plant-id",
        str(plant.pk),
        "--altitude-m",
        "1000",
        "--history-from",
        "2025-11-01",
        "--facts",
        "2025-11-01:92:70",
        "--reason",
        "Dated capacity declaration",
    )
    if zone == "Europe/Istanbul":
        call_command("set_method_facts", *args)
        assert PlantMethodFacts.objects.filter(plant=plant, revision=1).exists()
    else:
        with pytest.raises(CommandError) as error:
            call_command("set_method_facts", *args)
        assert str(error.value) == f"Forecast updates are not available in time zone {zone}."
        assert error.value.returncode == 2
        assert PlantMethodFacts.objects.filter(plant=plant).count() == int(revision)


def issue_yesterday(facts: PlantMethodFacts) -> None:
    yesterday = REFERENCE - timedelta(days=1)
    held_issue(facts, day=DAY, slot=yesterday, issued_at=yesterday, origin=MethodIssueOrigin.LIVE)


def healthy_at(system: System, at: datetime) -> None:
    recent_forecast(system, at)
    for phase in DispatcherPhase.values:
        record_dispatch_phase(phase, at)


@pytest.mark.parametrize(
    ("case", "missing"),
    [
        ("before", False),
        ("missing", True),
        ("failure", True),
        ("catch-up", False),
        ("without-facts", False),
        ("suspended", False),
        ("late-enrolment", False),
        ("unsupported-zone", False),
    ],
)
def test_the_morning_alarm_reads_eligible_live_issues_after_the_deadline(
    monkeypatch: pytest.MonkeyPatch, case: str, missing: bool
) -> None:
    system, plant = neutral_plant(monkeypatch)
    at = DUE
    if case != "without-facts":
        facts = enroll(
            system,
            plant,
            monkeypatch,
            at=DUE if case == "late-enrolment" else REFERENCE - timedelta(days=4),
        )
        if case == "before":
            issue_yesterday(facts)
        if case in ("missing", "failure", "catch-up"):
            job = pending_slot(plant, REFERENCE)
            if case == "failure":
                type(job).objects.filter(pk=job.pk).update(status="succeeded", finished_at=DUE)
                weather_issue(plant, facts, REFERENCE, refused=False)
            if case == "catch-up":
                catch_up = REFERENCE.replace(hour=6, minute=25)
                held_issue(
                    facts,
                    day=TOMORROW,
                    slot=catch_up,
                    issued_at=catch_up,
                    reference_at=REFERENCE,
                    origin=MethodIssueOrigin.LIVE,
                )
                at = catch_up + timedelta(seconds=30)
    if case == "before":
        at -= timedelta(seconds=1)
    if case == "suspended":
        Region.objects.filter(pk=system.region.pk).update(status="suspended")
    if case == "unsupported-zone":
        Region.objects.filter(pk=system.region.pk).update(timezone="Europe/Berlin")
    healthy_at(system, at)

    report = delivery_health(at)

    assert report.counts["tomorrow_missing"] == int(missing)
    assert ("tomorrow_missing" in report.alarms) is missing
    assert report.healthy is not missing


def late_check(plant: Plant, reference: datetime, delay: int, outcome: str = "late") -> None:
    from pyracast.method_forecasts.models import MethodSlotJob

    job, _ = MethodSlotJob.objects.get_or_create(
        plant=plant, slot_at=reference, defaults={"available_at": reference}
    )
    at = reference + timedelta(minutes=delay)
    MethodCheck.objects.create(
        job=job,
        check_at=at,
        started_at=at,
        finished_at=at,
        issued=[],
        late_days=[reference.date().isoformat()] if outcome == "late" else [],
        runs=[{"outcome": outcome}],
        meter_day_complete=False,
    )


@pytest.mark.parametrize(
    ("outcomes", "zone", "listed"),
    [
        (["late", "late", "late"], "Europe/Istanbul", True),
        (["late", "late"], "Europe/Istanbul", False),
        (["key_refused", "transient", "permanent_gap"], "Europe/Istanbul", False),
        (["late", "late", "late"], "Europe/Berlin", False),
    ],
)
def test_late_weather_counts_distinct_recent_mornings_without_an_alarm(
    monkeypatch: pytest.MonkeyPatch, outcomes: list[str], zone: str, listed: bool
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=15))
    issue_yesterday(facts)
    Region.objects.filter(pk=system.region.pk).update(timezone=zone)
    at = REFERENCE + timedelta(minutes=19)
    healthy_at(system, at)
    late_check(plant, REFERENCE - timedelta(days=14), 15)
    for days, outcome in enumerate(outcomes):
        late_check(plant, REFERENCE - timedelta(days=days), 15, outcome)
    late_check(plant, REFERENCE, 16, outcomes[0])

    report = delivery_health(at)

    assert report.counts["morning_weather_late"] == int(listed)
    assert "morning_weather_late" not in report.alarms
    assert report.healthy


def test_the_missing_forecast_reason_keeps_its_day_after_plant_midnight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=4))
    at = REFERENCE.replace(hour=21, minute=10)
    healthy_at(system, at)
    monkeypatch.setattr(timezone, "now", lambda: at)
    client, admin = verified_admin()

    answering_broker(monkeypatch)
    overview = client.get("/admin/")
    assert b"Missing forecasts" in overview.content
    assert b"The next day&#x27;s forecast is still missing" in overview.content
    response = client.get("/admin/plants/", {"issue": "tomorrow_missing", "q": plant.name})
    assert b"No forecast for 4 Dec. Expected update: 3 Dec 2026, 08:40 +03" in response.content
    assert b'href="?issue=tomorrow_missing"' in response.content
    html = response.content.decode()
    assert html.index(">Plant</th>") < html.index(">Why listed</th>") < html.index(">Review</th>")
    UserLanguagePreference.objects.create(user=admin, language="tr")
    translated = client.get("/admin/plants/", {"issue": "tomorrow_missing"}).content.decode()
    assert "4 Ara için tahmin yok. Beklenen güncelleme: 3 Ara 2026, 08:40 +03" in translated


def test_the_console_explains_the_consequences_of_a_move_to_an_unqualified_zone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = neutral_plant(monkeypatch)
    request_location_change(
        system.member,
        system.region.pk,
        system.tenant.pk,
        expected_revision=system.region.revision,
        latitude=52,
        longitude=13,
        timezone="Europe/Berlin",
    )
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(system.region.pk,))
    html = client.get(url).content.decode()
    warning = "If you approve, forecasts are not updated in time zone Europe/Berlin"
    changed = "The time zone changes from Europe/Istanbul to Europe/Berlin"
    assert warning in html
    start = html.rindex("callout--warn", 0, html.index(warning))
    block = html[start : html.index("</div>", start)]
    assert block.index(warning) < block.index(changed) < block.index("approval")

    Region.objects.filter(pk=system.region.pk).update(timezone="Europe/Berlin")
    assert b"Forecasts are not updated in time zone Europe/Berlin." in client.get(url).content


def test_repeated_late_weather_is_listed_for_review_in_turkish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=4))
    issue_yesterday(facts)
    at = REFERENCE + timedelta(minutes=19)
    healthy_at(system, at)
    monkeypatch.setattr(timezone, "now", lambda: at)
    for days in range(3):
        late_check(plant, REFERENCE - timedelta(days=days), 15)
    client, admin = verified_admin()
    answering_broker(monkeypatch)
    overview = client.get("/admin/").content.decode()
    assert "Recent outcomes need review" in overview
    assert "Morning weather data late" in overview
    assert "Scheduled in the last 24 hours" not in overview

    UserLanguagePreference.objects.create(user=admin, language="tr")
    page = client.get("/admin/plants/", {"issue": "morning_weather_late"})
    assert "Son 14 günde 3 sabah hava verisi geç geldi" in page.content.decode()


def test_morning_and_meter_paths_do_not_read_the_customer_schedule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.scheduler import _schedule
    from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
    from pyracast.notifications.reminder_slot import update_slot

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=4))
    plant.refresh_from_db()
    system.binding.region = plant.region
    meter = connect(plant, system.admin)
    at = REFERENCE.replace(hour=6)
    job_ids = enqueue_connection(meter, NEXT_NIGHT)
    job = EpiasCollectionJob.objects.get(
        pk__in=job_ids, target_date=NEXT_NIGHT.date() - timedelta(days=1)
    )
    reminder = ReminderSchedule(region=system.region)
    delivery = NotificationDelivery(schedule=reminder, binding=system.binding, scheduled_for=at)
    with CaptureQueriesContext(connection) as statements:
        _schedule(facts, REFERENCE - timedelta(seconds=1))
        _schedule(facts, REFERENCE)
        method_job = MethodSlotJob.objects.get(plant=plant, slot_at=REFERENCE)
        monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
        assert (
            runtime._claim(
                runtime.Scope(method_job.pk, plant.pk, system.region.pk, system.tenant.pk)
            )
            is not None
        )
        assert update_slot(delivery) == REFERENCE
        computable_period(plant, at)
        in_update_window(at)
        enqueue_connection(meter, NEXT_NIGHT)
        _current(job)

    assert not [
        query["sql"] for query in statements if "forecasts_collectionschedule" in query["sql"]
    ]


def test_the_past_day_console_starts_a_calculation_without_a_time_input(
    monkeypatch: pytest.MonkeyPatch,
    historical_plant: tuple[System, Plant, PlantMethodFacts],
) -> None:
    from pyracast.method_forecasts.models import RetrospectiveRequest

    system, _, facts = historical_plant
    monkeypatch.setattr(timezone, "now", lambda: NEXT_MORNING)
    client, _ = verified_admin()
    url = reverse("admin:workspace_retrospective", args=(system.region.pk,))
    content = client.get(url).content
    response = client.post(url, {"first_day": DAY, "last_day": DAY, "expected_facts": facts.pk})
    assert (b'name="times"' in content, response.status_code) == (False, 302)
    assert b"Previous day, 08:40 plant time" in content
    assert RetrospectiveRequest.objects.get().times == ["08:40"]


@pytest.mark.parametrize("kind", ["same-cell", "changed", "height", "expired"])
def test_grid_cell_changes_use_each_plant_point_and_expire(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    system, plant = neutral_plant(monkeypatch)
    sibling_plant(system)
    run_at = REFERENCE.replace(hour=0, minute=0)
    if kind == "expired":
        run_at -= timedelta(days=15)
    previous = run_at - timedelta(days=1)
    held_run(previous, fetched_at=previous + timedelta(hours=1))
    held_run(
        run_at,
        fetched_at=run_at + timedelta(hours=1),
        cell_latitude=39 if kind in ("same-cell", "height") else 39.05,
        elevation_m=1050 if kind == "height" else 1000,
    )
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
    client, _ = verified_admin()
    url = "/admin/plants/"
    issue = {"issue": "weather_grid_cell_changed"}
    assert client.get(url, issue).status_code == 200

    with CaptureQueriesContext(connection) as initial:
        report = delivery_health(REFERENCE)
        page = client.get(url, issue)
    for days in range(2, 6):
        earlier = run_at - timedelta(days=days)
        held_run(earlier, fetched_at=earlier + timedelta(hours=1))
    with CaptureQueriesContext(connection) as scaled:
        assert delivery_health(REFERENCE).counts == report.counts
        response = client.get(url, issue)

    changed = kind in ("changed", "height")
    assert report.counts["weather_grid_cell_changed"] == int(changed)
    assert "weather_grid_cell_changed" not in report.alarms
    assert len(scaled) == len(initial)
    assert [row.id for row in response.context["plants"]] == ([plant.region_id] if changed else [])
    assert page.context["plants"] == response.context["plants"]
    if changed:
        phrase = b"height changed since the run of" if kind == "height" else b"since the run of"
        assert phrase in response.content
        assert b"3 Dec 2026, 00:00 UTC" in response.content
