from dataclasses import replace
from datetime import UTC, time, timedelta
from functools import partial

import httpx
import pytest

from pyracast import update_clock
from pyracast.background.deadlines import LEASE
from pyracast.forecast_method.contract import Member, MethodInput, MethodOutput
from pyracast.forecasts.models import CollectionJob
from pyracast.method_forecasts import issue, runtime
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.kinds import COLLECTION
from tests.support import morning as morning_support
from tests.support.method_issues import enroll, neutral_plant, pending_slot
from tests.support.morning import (
    AFTER,
    CATCH_UP,
    DAY,
    DAYS,
    GFS,
    ICON,
    MINUTE,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    WINDOW,
    Morning,
    hold_run,
    is_gate,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)
QUEUE_DELAY = timedelta(seconds=45)


@pytest.mark.parametrize("single_check", [False, True])
def test_a_late_final_window_claim_still_requests_and_issues(
    morning: Morning, single_check: bool
) -> None:
    morning_version(morning)
    at = WINDOW[2] if single_check else WINDOW[-1]
    if single_check:
        morning.monkeypatch.setattr(update_clock, "WINDOW_CHECKS_UTC", (time(5, 50, tzinfo=UTC),))
    else:
        morning.transport(lambda _: httpx.Response(503))
        for check in WINDOW[:-1]:
            morning.cycle(check + TICK)
    morning.transport()
    morning.cycle(at + QUEUE_DELAY)
    assert len(morning.received) == len(Member)
    assert list(morning.rows().values_list("status", flat=True)) == ["issued"] * 3
    assert morning.checks().get(check_at=at).started_at == at + QUEUE_DELAY


def test_a_late_final_catch_up_claim_still_checks(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(
        lambda request: httpx.Response(400) if is_gate(request, ICON) else weather(request)
    )
    for at in (*WINDOW, *CATCH_UP[:-1]):
        morning.cycle(at + TICK)
    morning.transport()
    at = CATCH_UP[-1]
    morning.cycle(at + QUEUE_DELAY)
    assert len(morning.received) == 1
    assert is_gate(morning.received[0], ICON)
    assert morning.checks().get(check_at=at).started_at == at + QUEUE_DELAY


@pytest.mark.parametrize("hold", [True, False])
def test_the_first_cycle_holds_provider_publication_only_until_catch_up(
    morning: Morning, hold: bool
) -> None:
    if not hold:
        pending_slot(morning.plant, REFERENCE)
    at = WINDOW[2] if hold else CATCH_UP[0]
    published = morning.cycle(at + TICK, deliver=False)
    provider = CollectionJob.objects.get(
        binding=morning.system.binding, endpoint="forecasts", scheduled_for=WINDOW[2]
    )
    assert morning.job().status == "pending"
    assert (provider.pk not in published[COLLECTION.queue]) is hold


def test_plants_at_one_point_share_a_partial_run_within_each_check(morning: Morning) -> None:
    system = morning.system
    system.member.username = "first-member"
    system.member.save(update_fields=("username",))
    system.admin.username = "first-admin"
    system.admin.save(update_fields=("username",))
    system.account.external_account_id = "first-customer"
    system.account.save(update_fields=("external_account_id",))
    with morning.monkeypatch.context() as clock:
        other, plant = neutral_plant(clock)
        enroll(other, plant, clock, at=REFERENCE - 4 * DAY)
    morning_version(morning)

    def partial_gfs(request: httpx.Request) -> httpx.Response:
        if is_gate(request, GFS):
            morning.now += TICK
            return weather(request, missing=9)
        return weather(request)

    for at in WINDOW[:2]:
        morning.transport(partial_gfs)
        morning.cycle(at + TICK)
        assert sum(is_gate(request, GFS) for request in morning.received) == 1
    assert (
        MethodSlotJob.objects.filter(slot_at=REFERENCE, methodcheck__check_at=WINDOW[1]).count()
        == 2
    )


def test_a_calculation_retry_keeps_the_failed_checks_observations(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(
        lambda request: (
            httpx.Response(503 if morning.now >= WINDOW[-1] else 400)
            if is_gate(request, ICON)
            else weather(request)
        )
    )
    for at in WINDOW[:-1]:
        morning.cycle(at + TICK)
    forecast = issue.forecast

    def fail_today(version: str, inputs: MethodInput) -> MethodOutput:
        if inputs.target_days == (TODAY,):
            raise ValueError("Forecast calculation failed")
        return forecast(version, inputs)

    started = WINDOW[-1] + TICK
    with morning.monkeypatch.context() as calculation:
        calculation.setattr(issue, "forecast", fail_today)
        morning.cycle(started)
    assert list(morning.rows().values_list("target_date", flat=True)) == [TOMORROW, AFTER]
    assert not morning.checks().filter(check_at=WINDOW[-1]).exists()
    before = len(morning.received)
    retry = morning.job()
    assert retry.check_retry is not None
    morning.cycle(retry.available_at)
    assert len(morning.received) == before
    record = morning.checks().get(check_at=WINDOW[-1])
    assert record.started_at == started
    assert {(run["outcome"], run["requested"]) for run in record.runs if run["member"] == ICON} == {
        ("transient", True)
    }
    assert [row["day"] for row in record.issued] == [day.isoformat() for day in DAYS]
    assert record.late_days == []
    assert morning.job().check_retry is None


def test_a_reclaim_after_a_service_outage_does_not_blame_late_weather(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()

    def stop(_: httpx.Request) -> httpx.Response:
        raise SystemExit

    morning.transport(stop)
    with pytest.raises(SystemExit):
        morning.cycle(WINDOW[-1] + TICK)
    assert not morning.checks().exists()
    morning.transport()
    morning.cycle(REFERENCE.replace(hour=6, minute=2))
    assert not morning.received
    record = morning.checks().get(check_at=WINDOW[-1])
    assert record.late_days == []
    assert {run["outcome"] for run in record.runs} == {"transient"}


def test_a_crash_after_the_last_window_issue_still_catches_up_missing_weather(
    morning: Morning,
) -> None:
    morning_version(morning)
    morning.hold_previous()

    def late_gfs(request: httpx.Request) -> httpx.Response:
        if is_gate(request, GFS) and morning.now < CATCH_UP[0] - 5 * MINUTE:
            return weather(request, missing=33)
        return weather(request)

    morning.transport(late_gfs)
    for at in WINDOW[:-1]:
        morning.cycle(at + TICK)
    assert set(morning.rows().values_list("target_date", flat=True)) == {TODAY, AFTER}

    def stop(*args: object) -> None:
        raise SystemExit

    started = WINDOW[-1] + TICK
    with morning.monkeypatch.context() as worker:
        worker.setattr(runtime, "_finish", stop)
        with pytest.raises(SystemExit):
            morning.cycle(started)
    tomorrow = morning.rows().get(target_date=TOMORROW)
    gate = gate_run(GFS, REFERENCE).isoformat()
    assert tomorrow.inputs["target_runs"][GFS]["initialised_at"] != gate
    morning.cycle(started + LEASE)
    assert (morning.job().phase, morning.job().available_at) == ("catch_up", CATCH_UP[0])
    morning.cycle(CATCH_UP[0] + TICK)
    latest = morning.rows().get(target_date=TOMORROW, slot_at=CATCH_UP[0])
    assert latest.inputs["target_runs"][GFS]["initialised_at"] == gate


def test_slow_provider_failures_leave_time_to_issue_held_forecasts(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()
    for member in (ICON, GFS):
        hold_run(member, gate_run(member, REFERENCE), REFERENCE, missing=9)
    elapsed = 0.0

    def unavailable(_: httpx.Request) -> httpx.Response:
        nonlocal elapsed
        elapsed += 24.0
        return httpx.Response(503)

    morning.transport(unavailable)
    morning.monkeypatch.setattr(
        morning_support,
        "deliver_method_issue",
        partial(runtime.deliver_method_issue, monotonic=lambda: elapsed),
    )
    morning.cycle(WINDOW[-1] + TICK)
    assert list(morning.rows().values_list("status", flat=True)) == ["issued"] * 3
    assert (morning.job().attempts, morning.job().last_error) == (0, "")
    assert len(morning.received) == 2
    assert any(
        run["outcome"] == "transient" and not run["requested"]
        for run in morning.checks().get().runs
    )


def test_a_day_with_short_history_can_issue_at_a_later_window_check(morning: Morning) -> None:
    morning_version(morning)
    forecast = issue.forecast

    def require_history(version: str, inputs: MethodInput) -> MethodOutput:
        output = forecast(version, inputs)
        if inputs.history:
            return output
        return replace(
            output,
            days=tuple(
                replace(day, status="short_analog_history", hours=())
                if day.day == TOMORROW
                else day
                for day in output.days
            ),
        )

    morning.monkeypatch.setattr(issue, "forecast", require_history)
    morning.cycle(WINDOW[0] + TICK)
    morning.cycle(WINDOW[1] + TICK)
    morning.hold_previous()
    morning.cycle(WINDOW[2] + TICK)
    (tomorrow,) = morning.rows().filter(target_date=TOMORROW)
    assert (tomorrow.status, tomorrow.slot_at, tomorrow.issued_at) == (
        "issued",
        REFERENCE,
        WINDOW[2] + TICK,
    )


def test_stale_and_pending_jobs_do_not_clear_the_weather_key_alarm(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(
        lambda request: httpx.Response(400) if is_gate(request, ICON) else weather(request)
    )
    for at in WINDOW:
        morning.cycle(at + TICK)
    morning.transport(lambda _: httpx.Response(403))
    morning.cycle(CATCH_UP[0] + TICK)

    def assert_alarm() -> None:
        report = delivery_health(morning.now, 5 * MINUTE)
        assert report.counts["weather_key_refused"] == 1
        assert "weather_key_refused" in report.alarms

    assert_alarm()
    pending_slot(morning.plant, WINDOW[2])
    morning.cycle(CATCH_UP[0] + 2 * TICK)
    assert MethodSlotJob.objects.get(plant=morning.plant, slot_at=WINDOW[2]).status == "stale"
    assert_alarm()
    morning.cycle(REFERENCE + DAY + TICK, deliver=False)
    assert (
        MethodSlotJob.objects.get(plant=morning.plant, slot_at=REFERENCE + DAY).status == "pending"
    )
    assert_alarm()


def test_a_clock_step_back_does_not_finish_a_check_before_it_started(morning: Morning) -> None:
    started = REFERENCE + 2 * TICK

    def step_back() -> None:
        morning.now = REFERENCE + TICK

    morning_version(morning, before_return=step_back)
    morning.cycle(started)
    record = morning.checks().get()
    assert (record.started_at, record.finished_at) == (started, started)
