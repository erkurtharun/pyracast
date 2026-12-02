import json
from datetime import UTC, datetime, timedelta
from io import StringIO

import httpx
import pytest
from django.conf import LazySettings
from django.core.management import call_command
from django.db.models import QuerySet
from django.utils import timezone

from pyracast.forecast_method.contract import Member
from pyracast.forecasts.models import CollectionEndpoint, CollectionJob, CollectionSchedule
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.store import store_series
from pyracast.method_forecasts.fetching import Fetches
from pyracast.method_forecasts.inputs import WeatherSite
from pyracast.method_forecasts.runtime import deliver_method_issue, plant_facts
from pyracast.openmeteo.access import configured_access
from pyracast.openmeteo.fetch import fetch_run
from pyracast.openmeteo.series import HourWindow, Model, Point
from pyracast.plants.models import MethodIssue, Plant, PlantConfiguration
from tests.support.domain import System
from tests.support.hosted_weather import recorded_history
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

UPDATE_CLOCK_START = datetime(2026, 6, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
EARLY = SLOT - HOUR
TODAY = SLOT.date()
ICON_RUN = datetime(2026, 11, 28, tzinfo=UTC)
ICON_KEY = f"{Member.ICON_GLOBAL.value}/{ICON_RUN.isoformat()}"


@pytest.fixture
def scheduled_plant(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant]:
    system, plant = neutral_plant(monkeypatch)
    CollectionSchedule.objects.create(
        region=system.region,
        times=["08:50", "09:50"],
        effective_from=UPDATE_CLOCK_START,
    )
    CollectionJob.objects.filter(
        binding=system.binding, endpoint=CollectionEndpoint.FORECASTS
    ).update(scheduled_for=UPDATE_CLOCK_START)
    return system, plant


def is_run(request: httpx.Request, model: Model, run: datetime) -> bool:
    return request.url.params["models"] == model and request.url.params["run"] == run.replace(
        tzinfo=None
    ).isoformat(timespec="minutes")


def partial_icon(request: httpx.Request) -> httpx.Response:
    response = recorded_history(request)
    if not is_run(request, Model.ICON_GLOBAL, ICON_RUN):
        return response
    answer = response.json()
    answer["hourly"]["direct_normal_irradiance"][8:11] = [None, None, None]
    return httpx.Response(200, json=answer)


def icon_rows() -> QuerySet[HostedRun]:
    return HostedRun.objects.filter(model=Model.ICON_GLOBAL, run_time=ICON_RUN)


def issues(plant: Plant, slot: datetime) -> QuerySet[MethodIssue]:
    return MethodIssue.objects.filter(plant=plant, slot_at=slot)


def run_slot(plant: Plant, slot: datetime, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(timezone, "now", lambda: slot)
    job = pending_slot(plant, slot)
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    return job.status


def test_recovered_run_serves_today_and_preserves_the_original_forecast_inputs(
    scheduled_plant: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    system, plant = scheduled_plant
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    requests = weather_transport(monkeypatch, partial_icon)

    assert run_slot(plant, EARLY, monkeypatch) == "succeeded"
    assert sum(is_run(request, Model.ICON_GLOBAL, ICON_RUN) for request in requests) == 1
    first = icon_rows().get()
    original = (first.pk, first.sha256)
    for offset in (1, 2):
        saved = issues(plant, EARLY).get(target_date=TODAY + offset * DAY)
        assert saved.inputs["target_runs"][Member.ICON_GLOBAL.value]["id"] == first.pk
    first_today = issues(plant, EARLY).get(target_date=TODAY)
    assert (
        first_today.inputs["target_runs"][Member.ICON_GLOBAL.value]["initialised_at"]
        == (ICON_RUN - DAY).isoformat()
    )
    assert first_today.inputs["provider_outcomes"][f"{ICON_KEY}/{TODAY.isoformat()}"] == (
        "incomplete_daylight"
    )

    requests = weather_transport(monkeypatch)
    assert run_slot(plant, SLOT, monkeypatch) == "succeeded"
    assert sum(is_run(request, Model.ICON_GLOBAL, ICON_RUN) for request in requests) == 1
    first, recovered = icon_rows().order_by("version")
    assert (first.version, recovered.version) == (1, 2)
    assert (first.pk, first.sha256) == original
    today = issues(plant, SLOT).get(target_date=TODAY)
    used = today.inputs["target_runs"][Member.ICON_GLOBAL.value]
    assert (used["id"], used["sha256"]) == (recovered.pk, recovered.sha256)
    tomorrow = issues(plant, EARLY).get(target_date=TODAY + DAY)
    assert tomorrow.inputs["target_runs"][Member.ICON_GLOBAL.value]["id"] == first.pk
    export = StringIO()
    call_command(
        "forecast_method_status",
        "--username",
        system.admin.username,
        "--plant-id",
        str(plant.pk),
        "--export-inputs",
        EARLY.isoformat(),
        stdout=export,
    )
    assert json.loads(export.getvalue())["digests_equal"] is True


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (200, None),
        (400, "provider_refused"),
        (403, "provider_access_denied"),
        (503, "provider_request_failed"),
    ],
)
def test_an_incomplete_run_gets_one_recovery_request_per_update(
    scheduled_plant: tuple[System, Plant],
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    status: int,
    outcome: str | None,
) -> None:
    system, plant = scheduled_plant
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)

    def partial_today_and_tomorrow(request: httpx.Request) -> httpx.Response:
        response = partial_icon(request)
        if not is_run(request, Model.ICON_GLOBAL, ICON_RUN):
            return response
        payload = response.json()
        payload["hourly"]["direct_normal_irradiance"][32] = None
        return httpx.Response(200, json=payload)

    weather_transport(monkeypatch, partial_today_and_tomorrow)
    assert run_slot(plant, EARLY, monkeypatch) == "succeeded"
    first = icon_rows().get()

    def answer(request: httpx.Request) -> httpx.Response:
        if is_run(request, Model.ICON_GLOBAL, ICON_RUN):
            return partial_today_and_tomorrow(request) if status == 200 else httpx.Response(status)
        return recorded_history(request)

    requests = weather_transport(monkeypatch, answer)
    assert run_slot(plant, SLOT, monkeypatch) == "succeeded"
    recoveries = [request for request in requests if is_run(request, Model.ICON_GLOBAL, ICON_RUN)]
    assert len(recoveries) == 1
    tomorrow = issues(plant, SLOT).get(target_date=TODAY + DAY)
    saved = issues(plant, SLOT).get(target_date=TODAY)
    assert (
        saved.inputs["target_runs"][Member.ICON_GLOBAL.value]["initialised_at"]
        == (ICON_RUN - DAY).isoformat()
    )
    if outcome is None:
        second = icon_rows().get(version=2)
        assert second.fetched_at == SLOT
        assert second.sha256 == first.sha256
        assert second.pk in tomorrow.inputs["weather_ids"]
    else:
        assert icon_rows().get().pk == first.pk
        assert tomorrow.inputs["provider_outcomes"][ICON_KEY] == outcome
        assert saved.inputs["provider_outcomes"][ICON_KEY] == outcome
    if status == 403:
        assert requests[-1] is recoveries[0]
        assert {row.inputs["provider_outcomes"]["access"] for row in issues(plant, SLOT)} == {
            "provider_access_denied"
        }


def test_same_day_forecast_uses_held_weather_when_recovery_could_exhaust_its_budget(
    scheduled_plant: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    system, plant = scheduled_plant
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    weather_transport(monkeypatch, partial_icon)
    assert run_slot(plant, EARLY, monkeypatch) == "succeeded"

    elapsed = 0.0

    def finish_day_ahead() -> None:
        nonlocal elapsed
        if calls[-1].target_days == (TODAY + DAY, TODAY + 2 * DAY):
            elapsed = 89.0

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal elapsed
        elapsed += 2.0
        return recorded_history(request)

    calls = fake_version(monkeypatch, before_return=finish_day_ahead)
    requests = weather_transport(monkeypatch, answer)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)

    deliver_method_issue(job.pk, monotonic=lambda: elapsed)

    today = issues(plant, SLOT).get(target_date=TODAY)
    assert today.status == "issued"
    assert (
        today.inputs["target_runs"][Member.ICON_GLOBAL.value]["initialised_at"]
        == (ICON_RUN - DAY).isoformat()
    )
    assert today.inputs["provider_outcomes"][ICON_KEY] == "compute_budget"
    assert not any(is_run(request, Model.ICON_GLOBAL, ICON_RUN) for request in requests)
    job.refresh_from_db()
    assert job.status == "succeeded"


def test_day_ahead_issues_follow_the_recovered_run_coverage_for_each_day(
    scheduled_plant: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    system, plant = scheduled_plant
    monkeypatch.setattr("tests.support.method_issues.HISTORY_FROM", TODAY + DAY)
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    model = Model.ICON_GLOBAL
    point = Point(39, 35)
    window = HourWindow(ICON_RUN, ICON_RUN + 3 * DAY)

    def partial(request: httpx.Request, gap: int) -> httpx.Response:
        response = recorded_history(request)
        if not is_run(request, model, ICON_RUN):
            return response
        payload = response.json()
        payload["hourly"]["direct_normal_irradiance"][gap] = None
        return httpx.Response(200, json=payload)

    first = fetch_run(
        configured_access(),
        model,
        point,
        ICON_RUN,
        window,
        now=lambda: EARLY,
        transport=httpx.MockTransport(lambda request: partial(request, 56)),
    )
    assert (
        store_series(HistoryItem(model, "single_run", ICON_RUN, window), first, point) == "stored"
    )
    requests = weather_transport(monkeypatch, lambda request: partial(request, 32))

    assert run_slot(plant, SLOT, monkeypatch) == "succeeded"

    tomorrow = issues(plant, SLOT).get(target_date=TODAY + DAY)
    after = issues(plant, SLOT).get(target_date=TODAY + 2 * DAY)
    earlier = ICON_RUN - DAY
    assert tomorrow.inputs["target_runs"][model.value]["initialised_at"] == earlier.isoformat()
    assert any(is_run(request, model, earlier) for request in requests)
    assert after.inputs["target_runs"][model.value]["id"] == icon_rows().get(version=2).pk


def test_a_recovery_outside_the_request_budget_leaves_the_held_run_intact(
    scheduled_plant: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    system, plant = scheduled_plant
    facts = enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    weather_transport(monkeypatch, partial_icon)
    assert run_slot(plant, EARLY, monkeypatch) == "succeeded"
    first = icon_rows().get()

    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    requests = weather_transport(monkeypatch)
    access = configured_access()
    site = WeatherSite(plant_facts(system.region, facts), facts, SLOT, access.mode)
    Fetches(access, site, lambda: 0, False).run()
    requests.clear()

    fetches = Fetches(access, site, lambda: 40.0, False)
    fetches.run_target(TODAY)

    assert requests == []
    assert fetches.outcomes[ICON_KEY] == "compute_budget"
    assert icon_rows().get().pk == first.pk


@pytest.mark.parametrize("settled", [False, True], ids=["known-gap", "settled"])
def test_held_runs_with_permanent_gaps_do_not_get_recovery_requests(
    scheduled_plant: tuple[System, Plant],
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    settled: bool,
) -> None:
    slot = SLOT if settled else datetime(2026, 6, 20, 6, 50, tzinfo=UTC)
    run = (slot - DAY if settled else slot).replace(hour=0, minute=0)
    fetched = run + (DAY if settled else 6 * HOUR)
    model = Model.ICON_GLOBAL if settled else Model.ECMWF_AIFS025_SINGLE
    system, plant = scheduled_plant
    assert plant.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
        created_at=slot - 4 * DAY
    )
    enroll(system, plant, monkeypatch, at=slot - 4 * DAY)
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    point = Point(39, 35)
    window = HourWindow(run, run + 3 * DAY)

    def partial(request: httpx.Request) -> httpx.Response:
        payload = recorded_history(request).json()
        if settled:
            payload["hourly"]["direct_normal_irradiance"][32] = None
        return httpx.Response(200, json=payload)

    series = fetch_run(
        configured_access(),
        model,
        point,
        run,
        window,
        now=lambda: fetched,
        transport=httpx.MockTransport(partial),
    )
    assert store_series(HistoryItem(model, "single_run", run, window), series, point) == "stored"

    def answer(request: httpx.Request) -> httpx.Response:
        if settled and is_run(request, model, ICON_RUN):
            return httpx.Response(400)
        return recorded_history(request)

    requests = weather_transport(monkeypatch, answer)
    assert run_slot(plant, slot, monkeypatch) == "succeeded"
    assert not any(is_run(request, model, run) for request in requests)
    today = issues(plant, slot).get(target_date=slot.date())
    assert (
        today.inputs["provider_outcomes"][
            f"{model.value}/{run.isoformat()}/{slot.date().isoformat()}"
        ]
        == "incomplete_daylight"
    )
    if not settled:
        assert (
            today.inputs["target_runs"][model.value]["initialised_at"]
            == (run - 6 * HOUR).isoformat()
        )
