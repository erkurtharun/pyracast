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
from pyracast.hosted_weather.models import HostedRun
from pyracast.method_forecasts.fetching import LAST_REQUEST_START, Fetches
from pyracast.method_forecasts.inputs import WeatherSite
from pyracast.method_forecasts.runtime import deliver_method_issue, plant_facts
from pyracast.openmeteo.access import configured_access
from pyracast.openmeteo.fetch import fetch_run
from pyracast.openmeteo.series import HourWindow, Model, Point
from pyracast.plants.models import MethodIssue, Plant, PlantConfiguration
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

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
EARLY = SLOT - HOUR
TODAY = SLOT.date()
ICON_RUN = datetime(2026, 11, 28, tzinfo=UTC)
ICON_KEY = f"{Member.ICON_GLOBAL.value}/{ICON_RUN.isoformat()}"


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
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    system, plant = neutral_plant(monkeypatch)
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


@pytest.mark.parametrize("status", [200, 400, 503])
def test_an_incomplete_run_gets_one_recovery_request_per_update(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, status: int
) -> None:
    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    weather_transport(monkeypatch, partial_icon)
    assert run_slot(plant, EARLY, monkeypatch) == "succeeded"
    first = icon_rows().get()

    def answer(request: httpx.Request) -> httpx.Response:
        if is_run(request, Model.ICON_GLOBAL, ICON_RUN):
            return partial_icon(request) if status == 200 else httpx.Response(status)
        return recorded_history(request)

    requests = weather_transport(monkeypatch, answer)
    assert run_slot(plant, SLOT, monkeypatch) == "succeeded"
    assert sum(is_run(request, Model.ICON_GLOBAL, ICON_RUN) for request in requests) == 1
    saved = issues(plant, SLOT).get(target_date=TODAY)
    assert (
        saved.inputs["target_runs"][Member.ICON_GLOBAL.value]["initialised_at"]
        == (ICON_RUN - DAY).isoformat()
    )
    if status == 200:
        second = icon_rows().get(version=2)
        assert second.fetched_at == SLOT
        assert second.sha256 == first.sha256
    else:
        assert icon_rows().get().pk == first.pk
        assert saved.inputs["provider_outcomes"][ICON_KEY] == (
            "provider_refused" if status == 400 else "provider_request_failed"
        )


def test_a_recovery_outside_the_request_budget_leaves_the_held_run_intact(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    system, plant = neutral_plant(monkeypatch)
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

    fetches = Fetches(access, site, lambda: LAST_REQUEST_START, False)
    fetches.run_target(TODAY)

    assert requests == []
    assert fetches.outcomes[ICON_KEY] == "compute_budget"
    assert icon_rows().get().pk == first.pk


@pytest.mark.parametrize("settled", [False, True], ids=["known-gap", "settled"])
def test_held_runs_with_permanent_gaps_do_not_get_recovery_requests(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, settled: bool
) -> None:
    from pyracast.hosted_weather.plan import HistoryItem
    from pyracast.hosted_weather.store import store_series

    slot = SLOT if settled else datetime(2026, 6, 20, 6, 50, tzinfo=UTC)
    run = (slot - DAY if settled else slot).replace(hour=0, minute=0)
    fetched = run + (DAY if settled else 6 * HOUR)
    model = Model.ICON_GLOBAL if settled else Model.ECMWF_AIFS025_SINGLE
    system, plant = neutral_plant(monkeypatch)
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
