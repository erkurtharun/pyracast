import json
import logging
import socket
from collections.abc import Callable
from datetime import UTC, date, datetime
from functools import partial
from io import StringIO

import httpx
import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import override_settings

from pyracast.openmeteo import fetch
from pyracast.openmeteo.access import access_for
from pyracast.openmeteo.client import open_client
from pyracast.plants.models import Plant
from pyracast.regions.models import Region
from tests.support.hosted_weather import recorded_history, refuse_socket
from tests.support.openmeteo import DEMO_KEY, clock, recorder
from tests.support.plant_operations import make_plant

FIRST_DAY = date(2026, 4, 7)
UNTIL = datetime(2026, 4, 7, tzinfo=UTC)
pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def no_provider_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket.socket, "connect", refuse_socket)


@pytest.fixture
def weather_plant(monkeypatch: pytest.MonkeyPatch) -> Plant:
    _, plant = make_plant(monkeypatch)
    move(plant, 39.0, 35.0)
    return plant


def move(plant: Plant, latitude: float, longitude: float) -> None:
    Region.objects.filter(pk=plant.region_id).update(
        latitude=latitude, longitude=longitude, timezone="UTC"
    )
    plant.refresh_from_db()


def command(
    plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    transport: httpx.MockTransport,
    stdout: StringIO,
    stderr: StringIO,
    *options: str,
) -> None:
    from pyracast.hosted_weather.management.commands import load_weather_history

    monkeypatch.setattr(load_weather_history, "now", clock)
    monkeypatch.setattr(fetch, "open_client", lambda _: open_client(transport))
    call_command(
        "load_weather_history",
        "--plant",
        str(plant.pk),
        "--from",
        FIRST_DAY.isoformat(),
        "--until",
        "2026-04-07T00:00Z",
        *options,
        stdout=stdout,
        stderr=stderr,
    )


@pytest.mark.parametrize(
    ("key", "debug", "expected"), [(DEMO_KEY, False, "paid"), ("", True, "free")]
)
def test_operator_load_uses_the_configured_hosts_and_keeps_modes(
    weather_plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    debug: bool,
    expected: str,
) -> None:
    from pyracast.hosted_weather.models import HostedRun

    requests: list[httpx.Request] = []
    output = StringIO()
    move(weather_plant, 39.005, 34.999)

    def respond(request: httpx.Request) -> httpx.Response:
        assert not connection.in_atomic_block
        return recorded_history(request)

    with override_settings(DEBUG=debug, PYRACAST_OPENMETEO_API_KEY=key):
        command(weather_plant, monkeypatch, recorder(requests, respond), output, StringIO())
    report = json.loads(output.getvalue())
    assert len(requests) == report["planned"] == report["stored"] == report["calls"] == 16
    assert report["held"] == 0
    assert report["mode"] == expected
    assert report["plant"] == weather_plant.pk
    assert report["incomplete"] == report["refused"] == []
    assert report["stopped"] is None
    assert report["by_kind"] == {"single_run": 16}
    assert sum(report["by_model"].values()) == 16
    prefix = "customer-" if key else ""
    assert {request.url.host for request in requests} == {f"{prefix}single-runs-api.open-meteo.com"}
    assert {request.url.params.get("apikey") for request in requests} == {key or None}
    assert {request.url.params["latitude"] for request in requests} == {"39.01"}
    assert {request.url.params["longitude"] for request in requests} == {"35.0"}
    assert set(HostedRun.objects.values_list("mode", flat=True)) == {expected}


@pytest.mark.parametrize(
    ("debug", "key", "options", "code"),
    [
        (False, "", (), "paid_mode_required"),
        (False, "bad key", (), "invalid_api_key"),
        (True, "", ("--max-calls", "15"), "call_budget_exceeded"),
        (True, "", ("--max-calls", "0"), "max-calls"),
    ],
)
def test_operator_load_refuses_unsafe_requests_before_contacting_the_provider(
    weather_plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    debug: bool,
    key: str,
    options: tuple[str, ...],
    code: str,
) -> None:
    from pyracast.hosted_weather.models import HostedRun

    requests: list[httpx.Request] = []
    with (
        override_settings(DEBUG=debug, PYRACAST_OPENMETEO_API_KEY=key),
        pytest.raises(CommandError, match=code) as error,
    ):
        command(weather_plant, monkeypatch, recorder(requests), StringIO(), StringIO(), *options)
    assert error.value.returncode == 2
    assert not requests
    assert not HostedRun.objects.exists()


def test_dry_run_reports_the_plan_without_fetching_or_storing(
    weather_plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.hosted_weather.models import HostedRun

    output = StringIO()
    requests: list[httpx.Request] = []
    with override_settings(DEBUG=True, PYRACAST_OPENMETEO_API_KEY=""):
        command(weather_plant, monkeypatch, recorder(requests), output, StringIO(), "--dry-run")
    report = json.loads(output.getvalue())
    assert report["planned"] == 16
    assert report["calls"] == report["stored"] == 0
    assert not requests
    assert not HostedRun.objects.exists()


def test_held_keys_are_scoped_to_the_rounded_point_and_mode(
    weather_plant: Plant,
) -> None:
    from pyracast.hosted_weather.history import load_history
    from pyracast.hosted_weather.models import HostedRun

    requests: list[httpx.Request] = []
    load = partial(
        load_history,
        weather_plant,
        FIRST_DAY,
        UNTIL,
        now=clock,
        sleep=refuse_socket,
        transport=recorder(requests, recorded_history),
        max_calls=16,
    )
    free = access_for("", production=False)
    paid = access_for(DEMO_KEY, production=True)
    first = load(access=free, dry_run=False)
    assert (first.planned, first.held, first.stored, first.calls) == (16, 0, 16, 16)
    ids = set(HostedRun.objects.values_list("pk", flat=True))
    move(weather_plant, 39.004, 35)
    same = load(access=free, dry_run=False)
    assert (same.planned, same.held, same.stored, same.calls) == (0, 16, 0, 0)
    paid_plan = load(access=paid, dry_run=True)
    assert (paid_plan.planned, paid_plan.held) == (16, 0)
    move(weather_plant, 39.005, 35)
    moved_plan = load(access=free, dry_run=True)
    assert (moved_plan.planned, moved_plan.held) == (16, 0)
    assert set(HostedRun.objects.values_list("pk", flat=True)) == ids
    assert len(requests) == 16


def test_interrupted_history_resumes_at_the_first_unstored_request(
    weather_plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.hosted_weather.models import HostedRun

    requests: list[httpx.Request] = []
    output = StringIO()
    with override_settings(DEBUG=True, PYRACAST_OPENMETEO_API_KEY=""):
        command(
            weather_plant,
            monkeypatch,
            recorder(requests, recorded_history),
            output,
            StringIO(),
            "--from",
            "2026-04-05",
            "--until",
            "2026-04-05T18:00Z",
        )
        assert HostedRun.objects.count() == 18
        requests.clear()
        output = StringIO()

        def interrupt(request: httpx.Request) -> httpx.Response:
            if len(requests) == 5:
                return httpx.Response(200, json={})
            return recorded_history(request)

        with pytest.raises(CommandError, match="invalid_provider_schema") as error:
            command(weather_plant, monkeypatch, recorder(requests, interrupt), output, StringIO())
        assert error.value.returncode == 1
        report = json.loads(output.getvalue())
        assert (report["planned"], report["stored"], report["calls"]) == (10, 4, 5)
        assert HostedRun.objects.count() == 22
        failed = requests[-1].url
        requests.clear()
        output = StringIO()
        command(
            weather_plant,
            monkeypatch,
            recorder(requests, recorded_history),
            output,
            StringIO(),
        )
        resumed = json.loads(output.getvalue())
    assert (resumed["planned"], resumed["held"], resumed["stored"], resumed["calls"]) == (
        6,
        10,
        6,
        6,
    )
    assert requests[0].url == failed
    assert HostedRun.objects.count() == 28


@pytest.mark.parametrize(
    ("statuses", "max_calls", "calls", "stored", "stopped", "minimum_sleeps"),
    [
        ([503], 20, 17, 16, None, [30]),
        ([503, 503, 503], 20, 3, 0, "provider_request_failed", [30, 60]),
        ([429], 20, 17, 16, None, [7]),
        ([429], 16, 16, 15, "call_budget_exceeded", [7]),
        ([400], 16, 16, 15, None, []),
        ([401], 16, 1, 0, "provider_access_denied", []),
        ([403], 16, 1, 0, "provider_access_denied", []),
    ],
)
def test_history_retries_transient_responses_and_stops_when_continuing_is_unsafe(
    weather_plant: Plant,
    statuses: list[int],
    max_calls: int,
    calls: int,
    stored: int,
    stopped: str | None,
    minimum_sleeps: list[int],
) -> None:
    from pyracast.hosted_weather.history import load_history

    sleeps: list[float] = []
    queue = iter(statuses)

    def respond(request: httpx.Request) -> httpx.Response:
        status = next(queue, None)
        if status is None:
            return recorded_history(request)
        return httpx.Response(
            status, headers={"Retry-After": "7"}, json={"error": True, "reason": "No archived run"}
        )

    report = load_history(
        weather_plant,
        FIRST_DAY,
        UNTIL,
        access=access_for("", production=False),
        now=clock,
        sleep=sleeps.append,
        transport=httpx.MockTransport(respond),
        max_calls=max_calls,
        dry_run=False,
    )
    assert (report.calls, report.stored, report.stopped) == (calls, stored, stopped)
    assert len(sleeps) == len(minimum_sleeps)
    assert all(actual >= minimum for actual, minimum in zip(sleeps, minimum_sleeps, strict=True))
    if statuses == [400]:
        assert len(report.refused) == 1
        assert report.refused[0].model == "icon_global"
        assert report.refused[0].reason == "No archived run"
    else:
        assert not report.refused


@pytest.mark.parametrize(
    ("status", "stopped", "exit_code"),
    [
        (200, None, 0),
        (400, None, 0),
        (500, "provider_request_failed", 1),
        (401, "provider_access_denied", 2),
        (422, "provider_refused", 1),
        (201, "invalid_provider_schema", 1),
    ],
)
def test_paid_history_reports_outcomes_without_exposing_the_key_or_coordinates(
    weather_plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    status: int,
    stopped: str | None,
    exit_code: int,
) -> None:
    from pyracast.hosted_weather.models import HostedRun

    for logger in ("httpx", "httpcore", "pyracast"):
        caplog.set_level(logging.DEBUG, logger)
    output, progress = StringIO(), StringIO()
    requests: list[httpx.Request] = []
    error_text = ""

    def respond(request: httpx.Request) -> httpx.Response:
        if status == 201:
            answer = recorded_history(request).json()
            times = answer["hourly"]["time"]
            times[0] = times[1]
            return httpx.Response(200, json=answer)
        if status == 200 or (status == 400 and len(requests) > 1):
            return recorded_history(request)
        return httpx.Response(status, json={"reason": "No archived run"})

    from pyracast.hosted_weather.management.commands import load_weather_history

    monkeypatch.setattr(load_weather_history, "sleep", lambda _: None)
    with override_settings(DEBUG=False, PYRACAST_OPENMETEO_API_KEY=DEMO_KEY):
        invoke: Callable[[], None] = partial(
            command,
            weather_plant,
            monkeypatch,
            recorder(requests, respond),
            output,
            progress,
        )
        if exit_code:
            with pytest.raises(CommandError, match=str(stopped)) as error:
                invoke()
            assert error.value.returncode == exit_code
            error_text = str(error.value)
            assert not HostedRun.objects.exists()
        else:
            invoke()
    assert json.loads(output.getvalue())["stopped"] == stopped
    cli = output.getvalue() + progress.getvalue() + error_text
    assert all(value not in cli for value in ("apikey", "latitude", "longitude", "39.0", "35.0"))
    with connection.cursor() as cursor:
        cursor.execute("SELECT row_to_json(r)::text FROM hosted_weather_hostedrun r")
        rows = "\n".join(row for (row,) in cursor.fetchall())
    assert DEMO_KEY not in cli + caplog.text + rows
    assert all(DEMO_KEY not in record.getMessage() for record in caplog.records)
    assert "apikey" not in rows
