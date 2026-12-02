from datetime import UTC, datetime, timedelta

import httpx
import pytest
from django.conf import LazySettings
from django.utils import timezone

from pyracast.background.deadlines import LEASE
from pyracast.forecasts.models import CollectionSchedule
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.store import store_series
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.openmeteo.access import configured_access
from pyracast.openmeteo.fetch import fetch_run
from pyracast.openmeteo.series import HourWindow, Model
from pyracast.plants.models import MethodIssue, Plant
from tests.support.hosted_weather import POINT, recorded_history
from tests.support.method_issues import (
    SLOT,
    enroll,
    fake_version,
    neutral_plant,
    pending_slot,
    recorded_access,
    weather_transport,
)

pytestmark = pytest.mark.django_db(transaction=True)
DAY = timedelta(days=1)
EARLY = SLOT - timedelta(hours=1)
HELD_RUN = datetime(2026, 11, 27, tzinfo=UTC)


def hold_runs(*models: Model) -> None:
    for model in models:
        for run in (HELD_RUN - DAY, HELD_RUN):
            window = HourWindow(run, run + 3 * DAY)
            series = fetch_run(
                configured_access(),
                model,
                POINT,
                run,
                window,
                now=lambda: EARLY - timedelta(seconds=1),
                transport=httpx.MockTransport(recorded_history),
            )
            assert (
                store_series(HistoryItem(model, "single_run", run, window), series, POINT)
                == "stored"
            )


@pytest.fixture
def enrolled_plant(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Plant:
    system, plant = neutral_plant(monkeypatch)
    CollectionSchedule.objects.create(
        region=system.region, times=["08:50", "09:50"], effective_from=EARLY - DAY
    )
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    monkeypatch.setattr(timezone, "now", lambda: EARLY)
    return plant


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_key_finishes_from_held_weather_and_the_next_update_can_fetch(
    enrolled_plant: Plant, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    hold_runs(Model.ICON_GLOBAL, Model.GFS_GLOBAL)
    fake_version(monkeypatch)
    requests = weather_transport(monkeypatch, lambda _: httpx.Response(status))
    job = pending_slot(enrolled_plant, EARLY)

    deliver_method_issue(job.pk)

    job.refresh_from_db()
    assert (job.status, job.attempts) == ("succeeded", 1)
    assert len(requests) == 1
    rows = list(
        MethodIssue.objects.filter(plant=enrolled_plant, slot_at=EARLY).order_by("target_date")
    )
    assert [row.target_date for row in rows] == [EARLY.date() + offset * DAY for offset in range(3)]
    assert all(
        row.inputs["provider_outcomes"]["access"] == "provider_access_denied" for row in rows
    )
    for model in (Model.ICON_GLOBAL, Model.GFS_GLOBAL):
        assert rows[1].inputs["target_runs"][model.value]["initialised_at"] == HELD_RUN.isoformat()

    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    requests = weather_transport(monkeypatch)
    next_job = pending_slot(enrolled_plant, SLOT)
    deliver_method_issue(next_job.pk)
    next_job.refresh_from_db()
    assert next_job.status == "succeeded"
    assert requests
    assert all(
        "access" not in row.inputs["provider_outcomes"]
        for row in MethodIssue.objects.filter(plant=enrolled_plant, slot_at=SLOT)
    )


def test_a_refused_key_leaves_a_recoverable_held_run_untouched(
    enrolled_plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = EARLY.replace(hour=0, minute=0)
    model = Model.GFS_GLOBAL
    window = HourWindow(run, run + 3 * DAY)

    def partial(request: httpx.Request) -> httpx.Response:
        payload = recorded_history(request).json()
        payload["hourly"]["direct_normal_irradiance"][32] = None
        return httpx.Response(200, json=payload)

    series = fetch_run(
        configured_access(),
        model,
        POINT,
        run,
        window,
        now=lambda: EARLY - timedelta(minutes=1),
        transport=httpx.MockTransport(partial),
    )
    assert store_series(HistoryItem(model, "single_run", run, window), series, POINT) == "stored"
    fake_version(monkeypatch)
    requests = weather_transport(monkeypatch, lambda _: httpx.Response(403))
    job = pending_slot(enrolled_plant, EARLY)

    deliver_method_issue(job.pk)

    job.refresh_from_db()
    assert job.status == "succeeded"
    (request,) = requests
    assert request.url.params["models"] == Model.ICON_GLOBAL
    tomorrow = job.slot_at.date() + DAY
    issue = MethodIssue.objects.get(plant=enrolled_plant, slot_at=EARLY, target_date=tomorrow)
    outcomes = issue.inputs["provider_outcomes"]
    assert outcomes["access"] == "provider_access_denied"
    assert (
        outcomes[f"{model.value}/{run.isoformat()}/{tomorrow.isoformat()}"] == "incomplete_daylight"
    )


def test_redelivery_keeps_a_recorded_key_refusal_across_stages(
    enrolled_plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    hold_runs(Model.ICON_GLOBAL, Model.GFS_GLOBAL)
    requests = weather_transport(monkeypatch, lambda _: httpx.Response(403))
    job = pending_slot(enrolled_plant, EARLY)

    def interrupt_today() -> None:
        if calls[-1].target_days == (EARLY.date(),):
            raise SystemExit

    calls = fake_version(monkeypatch, before_return=interrupt_today)
    with pytest.raises(SystemExit):
        deliver_method_issue(job.pk)
    assert len(requests) == 1
    ahead = MethodIssue.objects.filter(plant=enrolled_plant, slot_at=EARLY)
    assert ahead.count() == 2
    assert all(
        row.inputs["provider_outcomes"]["access"] == "provider_access_denied" for row in ahead
    )

    requests = weather_transport(monkeypatch)
    fake_version(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: EARLY + LEASE + timedelta(seconds=1))
    deliver_method_issue(job.pk)

    assert requests == []
    today = ahead.get(target_date=EARLY.date())
    assert today.status == "issued"
    assert today.inputs["provider_outcomes"]["access"] == "provider_access_denied"
    job.refresh_from_db()
    assert (job.status, job.attempts) == ("succeeded", 2)


def test_a_refused_key_with_one_held_member_records_no_figures(
    enrolled_plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    hold_runs(Model.ICON_GLOBAL)
    requests = weather_transport(monkeypatch, lambda _: httpx.Response(401))
    job = pending_slot(enrolled_plant, EARLY)

    deliver_method_issue(job.pk)

    job.refresh_from_db()
    assert (job.status, job.attempts) == ("succeeded", 1)
    assert len(requests) == 1
    rows = list(MethodIssue.objects.filter(plant=enrolled_plant, slot_at=EARLY))
    assert len(rows) == 3 * len({row.version for row in rows}) > 0
    assert all(row.status == "too_few_members" for row in rows)
    assert all(
        (row.steps, row.payloads, row.outage_scenarios) == (None, None, None) for row in rows
    )


@pytest.mark.parametrize("status", [429, 503])
def test_a_temporary_failure_honours_the_retry_deadline(
    enrolled_plant: Plant, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    requests = weather_transport(
        monkeypatch, lambda _: httpx.Response(status, headers={"Retry-After": "600"})
    )
    job = pending_slot(enrolled_plant, EARLY)
    deliver_method_issue(job.pk)

    job.refresh_from_db()
    assert (job.status, job.attempts, job.last_error) == ("retry", 1, "provider_request_failed")
    assert job.available_at >= EARLY + timedelta(seconds=600)
    assert len(requests) == 1
    assert not MethodIssue.objects.filter(plant=enrolled_plant, slot_at=EARLY).exists()
