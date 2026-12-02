from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from django.conf import LazySettings
from django.db import transaction
from django.utils import timezone

from pyracast.background.deadlines import LEASE
from pyracast.forecast_method.contract import Member
from pyracast.forecasts.models import CollectionSchedule
from pyracast.hosted_weather.models import HostedRun
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts import issue, runtime
from pyracast.method_forecasts.assemble import daylight_starts, hours_on
from pyracast.method_forecasts.fetching import Fetches
from pyracast.method_forecasts.inputs import Prepared, WeatherSite, prepare
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.openmeteo.access import Mode, configured_access
from pyracast.plants.forecast_archive import forecast_cutoff
from pyracast.plants.models import MethodIssue, Plant
from tests.support.concurrency import committed_elsewhere
from tests.support.domain import System
from tests.support.hosted_weather import recorded_history
from tests.support.method_issues import (
    SLOT,
    enroll,
    fake_version,
    neutral_plant,
    pending_slot,
    recorded_access,
    scheduled_neutral_plant,
    weather_transport,
)

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
EARLY = SLOT - HOUR
TODAY = SLOT.date()
MIDNIGHT = datetime.combine(TODAY, time.min, UTC)


@pytest.fixture
def scheduled_plant(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant]:
    system, plant = neutral_plant(monkeypatch)
    CollectionSchedule.objects.create(
        region=system.region, times=["08:50", "09:50"], effective_from=EARLY
    )
    return system, plant


def aifs_gate(slot: datetime) -> datetime:
    return MIDNIGHT if slot == SLOT else MIDNIGHT - 6 * HOUR


def aifs_fallback(slot: datetime) -> datetime:
    return MIDNIGHT - (6 if slot == SLOT else 24) * HOUR


def with_missing_aifs_hour(
    request: httpx.Request, site: WeatherSite, *, fallback_status: int | None = None
) -> httpx.Response:
    response = recorded_history(request)
    query = request.url.params
    if query["models"] != Member.AIFS025.value:
        return response
    run = datetime.fromisoformat(query["run"]).replace(tzinfo=UTC)
    if run == aifs_fallback(site.slot) and fallback_status is not None:
        return httpx.Response(fallback_status, json={"reason": "Run unavailable"})
    if run != aifs_gate(site.slot):
        return response
    body = response.json()
    first_daylight = min(daylight_starts(site.plant.site, hours_on(TODAY, site.plant.timezone)))
    daylight_stamp = first_daylight + HOUR
    body["hourly"]["shortwave_radiation"][(daylight_stamp - run) // HOUR] = None
    return httpx.Response(200, json=body)


def target_rows(job: MethodSlotJob) -> list[MethodIssue]:
    return list(
        MethodIssue.objects.filter(plant_id=job.plant_id, slot_at=job.slot_at).order_by(
            "target_date", "version"
        )
    )


def saved_columns(row: MethodIssue) -> dict[str, object]:
    return {
        field.attname: getattr(row, field.attname)
        if field.name != "diagnostics"
        else {key: value for key, value in row.diagnostics.items() if key != "compute_seconds"}
        for field in MethodIssue._meta.concrete_fields
        if not field.primary_key
    }


@pytest.mark.parametrize(
    ("slot", "zone", "hours"),
    [
        (EARLY, "Europe/Istanbul", 24),
        (SLOT, "Europe/Istanbul", 24),
        (datetime(2027, 3, 28, 7, 50, tzinfo=UTC), "Europe/Berlin", 23),
        (datetime(2027, 10, 31, 8, 50, tzinfo=UTC), "Europe/Berlin", 25),
    ],
    ids=["early", "late", "spring", "autumn"],
)
def test_each_update_issues_three_days_from_two_computations(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    scheduled_plant: tuple[System, Plant],
    slot: datetime,
    zone: str,
    hours: int,
) -> None:
    system, plant = scheduled_plant
    system.region.timezone = system.binding.timezone = zone
    system.region.save(update_fields=("timezone",))
    system.binding.save(update_fields=("timezone",))
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    requests = weather_transport(monkeypatch)
    request_counts: list[int] = []
    inputs = fake_version(monkeypatch, before_return=lambda: request_counts.append(len(requests)))
    now = slot + timedelta(seconds=3)
    monkeypatch.setattr(timezone, "now", lambda: now)
    job = pending_slot(plant, slot)

    runtime.deliver_method_issue(job.pk)

    day = slot.astimezone(ZoneInfo(zone)).date()
    rows = target_rows(job)
    assert [(row.target_date, row.status) for row in rows] == [
        (day + offset * DAY, "issued") for offset in range(3)
    ]
    assert [received.target_days for received in inputs] == [(day + DAY, day + 2 * DAY), (day,)]
    assert inputs[1].history == tuple(run for run in inputs[0].history if run.day < day)
    assert request_counts == [len(requests)] * 2
    today = rows[0]
    assert (today.origin, today.slot_at, today.issued_at) == ("live", slot, now)
    assert today.cutoff_at == forecast_cutoff(day, system.binding) < slot
    assert today.inputs["target_days"] == [day.isoformat()]
    assert today.steps is not None
    assert today.payloads is not None
    assert today.outage_scenarios is not None
    assert len(today.steps) == hours
    start, end = local_day_bounds(day, zone)
    assert (today.steps[0]["start"], today.steps[-1]["end"]) == (
        start.isoformat(),
        end.isoformat(),
    )
    for resolution, count in (("30", 2 * hours), ("60", hours)):
        assert today.payloads[resolution]["complete"] is True
        assert len(today.payloads[resolution]["intervals"]) == count
        assert resolution in today.outage_scenarios


@pytest.mark.parametrize("lose_lease", [False, True])
def test_tomorrows_rows_commit_while_the_job_still_owns_its_lease(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, lose_lease: bool
) -> None:
    system, plant = scheduled_neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)
    replacement = uuid4()
    observed: list[tuple[list[date], str]] = []

    def inspect() -> None:
        held = MethodSlotJob.objects.get(pk=job.pk)
        observed.append(([row.target_date for row in target_rows(held)], held.status))
        if lose_lease:
            MethodSlotJob.objects.filter(pk=job.pk).update(lease_token=replacement)

    def while_computing() -> None:
        if len(calls) == 2:
            committed_elsewhere(inspect)

    calls = fake_version(monkeypatch, before_return=while_computing)
    runtime.deliver_method_issue(job.pk)

    assert observed == [([SLOT.date() + DAY, SLOT.date() + 2 * DAY], "running")]
    job.refresh_from_db()
    assert (job.status, job.lease_token) == (
        ("running", replacement) if lose_lease else ("succeeded", None)
    )
    assert [row.target_date for row in target_rows(job)] == [
        SLOT.date() + offset * DAY for offset in range(int(lose_lease), 3)
    ]


@pytest.mark.parametrize("fallback_status", [None, 400], ids=["available", "refused"])
def test_the_same_day_fallback_preserves_every_day_ahead_value(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, fallback_status: int | None
) -> None:
    system, plant = scheduled_neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    site = WeatherSite(runtime.plant_facts(system.region, facts), facts, SLOT, Mode.PAID)
    requests = weather_transport(
        monkeypatch,
        lambda request: with_missing_aifs_hour(request, site, fallback_status=fallback_status),
    )
    Fetches(configured_access(), site, lambda: 0, False).run()
    plant.refresh_from_db()
    configuration = plant.current_configuration
    assert configuration is not None
    expected = issue.compute_rows(site, configuration, prepare(site, SLOT, {}), lambda: 0)
    requests.clear()

    job = pending_slot(plant)
    runtime.deliver_method_issue(job.pk)

    rows = target_rows(job)
    assert [saved_columns(row) for row in rows if row.target_date > TODAY] == [
        saved_columns(row) for row in expected
    ]
    assert [row.target_date for row in rows] == [TODAY, TODAY + DAY, TODAY + 2 * DAY]
    fallback = aifs_fallback(SLOT)
    assert rows[0].status == "issued"
    assert rows[0].inputs["target_runs"][Member.AIFS025.value]["initialised_at"] == (
        (fallback if fallback_status is None else MIDNIGHT - DAY).isoformat()
    )
    assert rows[1].inputs["target_runs"][Member.AIFS025.value]["initialised_at"] == (
        aifs_gate(SLOT).isoformat()
    )
    assert [(request.url.params["models"], request.url.params["run"]) for request in requests] == [
        (Member.AIFS025.value, fallback.strftime("%Y-%m-%dT%H:%M"))
    ]


def test_an_extra_run_for_the_earlier_slot_does_not_change_the_later_day_ahead_inputs(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, scheduled_plant: tuple[System, Plant]
) -> None:
    system, plant = scheduled_plant
    facts = enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    calls = fake_version(monkeypatch)
    plant_facts = runtime.plant_facts(system.region, facts)
    early_site = WeatherSite(plant_facts, facts, EARLY, Mode.PAID)
    requests = weather_transport(
        monkeypatch, lambda request: with_missing_aifs_hour(request, early_site)
    )
    later_site = WeatherSite(plant_facts, facts, SLOT, Mode.PAID)
    history_run = aifs_fallback(EARLY)
    request_key = (Member.AIFS025.value, history_run.strftime("%Y-%m-%dT%H:%M"))

    def requested_run() -> bool:
        return any(
            (request.url.params["models"], request.url.params["run"]) == request_key
            for request in requests
        )

    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    with transaction.atomic():
        baseline_fetches = Fetches(configured_access(), later_site, lambda: 0, False)
        baseline_fetches.run()
        baseline = prepare(later_site, SLOT, baseline_fetches.outcomes)
        assert requested_run()
        transaction.set_rollback(True)

    monkeypatch.setattr(timezone, "now", lambda: EARLY)
    early = pending_slot(plant, EARLY)
    runtime.deliver_method_issue(early.pk)
    assert [row.target_date for row in target_rows(early)] == [TODAY, TODAY + DAY, TODAY + 2 * DAY]
    extra = HostedRun.objects.get(model=Member.AIFS025.value, first_hour=history_run)

    requests.clear()
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    late = pending_slot(plant)
    runtime.deliver_method_issue(late.pk)
    tomorrow = MethodIssue.objects.get(plant=plant, slot_at=SLOT, target_date=TODAY + DAY)
    assert extra.pk in tomorrow.inputs["weather_ids"]
    assert not requested_run()
    assert calls[2] == baseline.inputs
    assert tomorrow.inputs["history_sha256"] == baseline.manifest["history_sha256"]


@pytest.mark.parametrize("slot", [EARLY, SLOT], ids=["early", "late"])
@pytest.mark.parametrize(
    "failure",
    ["provider", "requests", "reserve", "reserve_after_fetch", "prepare", "method", "unexpected"],
)
def test_a_failed_same_day_stage_preserves_the_day_ahead_issue(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    scheduled_plant: tuple[System, Plant],
    slot: datetime,
    failure: Literal[
        "provider", "requests", "reserve", "reserve_after_fetch", "prepare", "method", "unexpected"
    ],
) -> None:
    system, plant = scheduled_plant
    facts = enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    monkeypatch.setattr(timezone, "now", lambda: slot)
    site = WeatherSite(runtime.plant_facts(system.region, facts), facts, slot, Mode.PAID)
    requests = weather_transport(
        monkeypatch,
        lambda request: with_missing_aifs_hour(
            request, site, fallback_status=429 if failure == "provider" else None
        ),
    )
    Fetches(configured_access(), site, lambda: 0, False).run()
    plant.refresh_from_db()
    configuration = plant.current_configuration
    assert configuration is not None
    calls = fake_version(monkeypatch)
    baseline = issue.compute_rows(site, configuration, prepare(site, slot, {}), lambda: 0)
    calls.clear()
    requests.clear()

    def prepare_input(
        weather_site: WeatherSite,
        as_of: datetime,
        outcomes: dict[str, str],
        *,
        target_days: tuple[date, ...] | None = None,
    ) -> Prepared:
        if target_days == (TODAY,):
            if failure == "prepare":
                raise ValueError("Invalid input")
            if failure == "unexpected":
                raise KeyError("Missing input")
        return prepare(weather_site, as_of, outcomes, target_days=target_days)

    def monitor_method() -> None:
        if failure == "method" and calls[-1].target_days == (TODAY,):
            raise ArithmeticError("Calculation failed")

    calls = fake_version(monkeypatch, before_return=monitor_method)
    monkeypatch.setattr(runtime, "prepare", prepare_input)
    budget_times = {
        "requests": (1.0, 89.0, 100.0),
        "reserve": (1.0, 90.0),
        "reserve_after_fetch": (1.0, 89.0, 89.0, 90.0),
    }
    late_times = iter(budget_times.get(failure, ()))

    def monotonic() -> float:
        if calls and failure in budget_times:
            return next(late_times, 100.0)
        return 0.0

    job = pending_slot(plant, slot)
    runtime.deliver_method_issue(job.pk, monotonic=monotonic)

    rows = target_rows(job)
    assert [saved_columns(row) for row in rows if row.target_date > TODAY] == [
        saved_columns(row) for row in baseline
    ]
    assert [row.target_date for row in rows] == [TODAY, TODAY + DAY, TODAY + 2 * DAY]
    today = rows[0]
    exhausted = failure == "provider" or failure in budget_times
    assert today.status == ("attempts_exhausted" if exhausted else "method_error")
    assert (today.payloads, today.outage_scenarios, today.steps) == (None, None, None)
    if failure == "provider":
        assert (
            today.inputs["provider_outcomes"][
                f"{Member.AIFS025.value}/{aifs_fallback(slot).isoformat()}"
            ]
            == "provider_request_failed"
        )
    if failure in ("requests", "reserve"):
        assert requests == []
    if failure == "reserve_after_fetch":
        assert len(requests) == 1
        assert [call.target_days for call in calls] == [(TODAY + DAY, TODAY + 2 * DAY)]
    job.refresh_from_db()
    assert (job.status, job.attempts, job.last_error, job.available_at) == (
        "succeeded",
        1,
        "",
        slot,
    )


@pytest.mark.parametrize(
    ("attempts", "access"),
    [(0, True), (4, True), (0, False)],
    ids=["attempts-remain", "final-attempt", "no-provider-access"],
)
def test_redelivery_completes_only_the_missing_day(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, attempts: int, access: bool
) -> None:
    system, plant = scheduled_neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    requests = weather_transport(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)
    job.attempts = attempts
    job.save(update_fields=("attempts",))

    def interrupt_same_day() -> None:
        if calls[-1].target_days == (TODAY,):
            raise SystemExit

    calls = fake_version(monkeypatch, before_return=interrupt_same_day)
    with pytest.raises(SystemExit):
        runtime.deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.attempts) == ("running", attempts + 1)
    before = target_rows(job)
    assert [row.target_date for row in before] == [TODAY + DAY, TODAY + 2 * DAY]

    calls = fake_version(monkeypatch)
    requests.clear()
    if not access:
        settings.DEBUG = False
        settings.PYRACAST_OPENMETEO_API_KEY = ""
    monkeypatch.setattr(timezone, "now", lambda: SLOT + LEASE + timedelta(seconds=1))
    runtime.deliver_method_issue(job.pk)

    job.refresh_from_db()
    assert (job.status, job.attempts) == ("succeeded", min(attempts + 2, 5))
    assert requests == []
    can_compute = not attempts and access
    assert [received.target_days for received in calls] == ([(TODAY,)] if can_compute else [])
    today, *day_ahead = target_rows(job)
    assert day_ahead == before
    assert (today.target_date, today.status) == (
        TODAY,
        "issued" if can_compute else "attempts_exhausted",
    )
    if not access:
        assert today.inputs["provider_outcomes"] == {"access": "paid_mode_required"}


@pytest.mark.parametrize(
    ("original_zone", "new_zone"), [("UTC", "Europe/Berlin"), ("Europe/Berlin", "UTC")]
)
@pytest.mark.parametrize("attempts", [0, 4], ids=["reclaimed", "exhausted"])
def test_redelivery_uses_the_original_site_and_dates_after_a_location_change(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    original_zone: str,
    new_zone: str,
    attempts: int,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    CollectionSchedule.objects.create(
        region=system.region, times=["00:50", "23:50"], effective_from=EARLY
    )
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch)
    system.region.timezone = system.binding.timezone = original_zone
    system.region.save(update_fields=("timezone",))
    system.binding.save(update_fields=("timezone",))
    slot = datetime.combine(TODAY, time(23, 50), UTC)
    day = slot.astimezone(ZoneInfo(original_zone)).date()
    monkeypatch.setattr(timezone, "now", lambda: slot)
    job = pending_slot(plant, slot)
    job.attempts = attempts
    job.save(update_fields=("attempts",))

    def interrupt_same_day() -> None:
        if calls[-1].target_days == (day,):
            raise SystemExit

    calls = fake_version(monkeypatch, before_return=interrupt_same_day)
    with pytest.raises(SystemExit):
        runtime.deliver_method_issue(job.pk)
    day_ahead = target_rows(job)
    assert [row.target_date for row in day_ahead] == [day + DAY, day + 2 * DAY]
    committed_site = {"latitude": 39.0, "longitude": 35.0, "timezone": original_zone}
    assert [row.inputs["site"] for row in day_ahead] == [committed_site, committed_site]

    system.region.timezone = new_zone
    system.region.latitude = 40.0
    system.region.longitude = 36.0
    system.region.save(update_fields=("timezone", "latitude", "longitude"))
    calls = fake_version(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: slot + LEASE + timedelta(seconds=1))
    runtime.deliver_method_issue(job.pk)

    rows = target_rows(job)
    assert [(row.version, row.origin, row.target_date) for row in rows] == [
        (day_ahead[0].version, "live", day + offset * DAY) for offset in range(3)
    ]
    today = rows[0]
    assert [saved_columns(row) for row in rows[1:]] == [saved_columns(row) for row in day_ahead]
    if attempts == 0:
        assert today.inputs["site"] == committed_site
        assert today.inputs["target_days"] == [day.isoformat()]
        assert today.status == "issued"
    else:
        assert (today.target_date, today.status) == (day, "attempts_exhausted")
        assert today.inputs == {"provider_outcomes": day_ahead[0].inputs["provider_outcomes"]}
    assert [received.target_days for received in calls] == ([] if attempts else [(day,)])
    job.refresh_from_db()
    assert (job.status, job.attempts) == ("succeeded", min(attempts + 2, 5))


@pytest.mark.parametrize("attempts", [0, 4], ids=["reclaimed", "exhausted"])
def test_redelivery_keeps_the_day_ahead_provider_refusal_and_held_fallback(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, attempts: int
) -> None:
    system, plant = scheduled_neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)
    job.attempts = attempts
    job.save(update_fields=("attempts",))
    gate = aifs_gate(SLOT)
    fallback = aifs_fallback(SLOT)
    refusal = f"{Member.AIFS025.value}/{gate.isoformat()}"

    def refuse_gate(request: httpx.Request) -> httpx.Response:
        query = request.url.params
        run = datetime.fromisoformat(query["run"]).replace(tzinfo=UTC)
        if query["models"] == Member.AIFS025.value and run == gate:
            return httpx.Response(400, json={"error": True, "reason": "Run unavailable"})
        return recorded_history(request)

    def interrupt_same_day() -> None:
        if calls[-1].target_days == (TODAY,):
            raise SystemExit

    def unexpected_request(request: httpx.Request) -> httpx.Response:
        pytest.fail(
            f"Redelivery requested {request.url.params['models']} at {request.url.params['run']}"
        )

    weather_transport(monkeypatch, refuse_gate)
    calls = fake_version(monkeypatch, before_return=interrupt_same_day)
    with pytest.raises(SystemExit):
        runtime.deliver_method_issue(job.pk)
    tomorrow, after = target_rows(job)
    assert (tomorrow.target_date, after.target_date) == (TODAY + DAY, TODAY + 2 * DAY)
    assert tomorrow.inputs["provider_outcomes"][refusal] == "provider_refused"
    assert tomorrow.inputs["target_runs"][Member.AIFS025.value]["initialised_at"] == (
        fallback.isoformat()
    )

    requests = weather_transport(monkeypatch, unexpected_request)
    calls = fake_version(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT + LEASE + timedelta(seconds=1))
    runtime.deliver_method_issue(job.pk)

    today, *_ = target_rows(job)
    assert (today.target_date, today.status) == (
        TODAY,
        "attempts_exhausted" if attempts else "issued",
    )
    assert today.inputs["provider_outcomes"] == tomorrow.inputs["provider_outcomes"]
    if not attempts:
        assert today.inputs["target_runs"][Member.AIFS025.value]["initialised_at"] == (
            fallback.isoformat()
        )
    assert requests == []
    job.refresh_from_db()
    assert (job.status, job.attempts) == ("succeeded", min(attempts + 2, 5))


def test_a_slot_with_its_same_day_issue_already_saved_only_finishes_the_job(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    system, plant = scheduled_neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    requests = weather_transport(monkeypatch)
    calls = fake_version(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)
    runtime.deliver_method_issue(job.pk)
    saved = [saved_columns(row) for row in target_rows(job)]
    assert [row["target_date"] for row in saved] == [TODAY, TODAY + DAY, TODAY + 2 * DAY]
    MethodSlotJob.objects.filter(pk=job.pk).update(status="pending", finished_at=None)
    calls.clear()
    requests.clear()

    runtime.deliver_method_issue(job.pk)

    job.refresh_from_db()
    assert (job.status, job.attempts) == ("succeeded", 2)
    assert calls == []
    assert requests == []
    assert [saved_columns(row) for row in target_rows(job)] == saved


def test_a_day_ahead_retry_publishes_all_three_days_when_it_succeeds(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    system, plant = scheduled_neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    calls = fake_version(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)
    with monkeypatch.context() as offline:
        weather_transport(offline, lambda _: httpx.Response(503))
        runtime.deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.attempts) == ("retry", 1)
    assert target_rows(job) == []
    assert calls == []

    weather_transport(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: job.available_at)
    runtime.deliver_method_issue(job.pk)

    assert [(row.target_date, row.status) for row in target_rows(job)] == [
        (TODAY + offset * DAY, "issued") for offset in range(3)
    ]
    assert [received.target_days for received in calls] == [
        (TODAY + DAY, TODAY + 2 * DAY),
        (TODAY,),
    ]
    job.refresh_from_db()
    assert (job.status, job.attempts, job.last_error) == ("succeeded", 2, "")
