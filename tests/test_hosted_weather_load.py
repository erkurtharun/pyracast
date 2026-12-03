import json
import logging
import socket
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from functools import partial
from io import StringIO

import httpx
import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, transaction
from django.db.transaction import TransactionManagementError
from django.test import override_settings

from pyracast.openmeteo import fetch
from pyracast.openmeteo.access import access_for
from pyracast.openmeteo.client import open_client
from pyracast.openmeteo.series import HourWindow, Model
from pyracast.plants.models import Plant
from pyracast.regions.models import Region
from tests.support.hosted_weather import POINT, recorded_history, refuse_socket
from tests.support.openmeteo import DEMO_KEY, clock, empty_run, recorder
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
    assert set(report) == {
        "mode",
        "plant",
        "planned",
        "held",
        "stored",
        "calls",
        "refused",
        "stopped",
        "by_model",
        "by_kind",
    }
    assert report["refused"] == []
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
        (True, "", ("--plant", "0"), "active plant"),
        (True, "", ("--from", "2026-4-7"), "YYYY-MM-DD"),
        (True, "", ("--from", "2026-04-31"), "valid dates"),
        (True, "", ("--until", "2026-04-06T23:00Z"), "between"),
        (True, "", ("--until", "2026-12-01T00:00Z"), "between"),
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


def test_history_stores_every_item_and_keeps_out_of_range_values(weather_plant: Plant) -> None:
    from pyracast.hosted_weather.history import load_history
    from pyracast.hosted_weather.models import HostedRun

    def respond(request: httpx.Request) -> httpx.Response:
        response = recorded_history(request)
        params = request.url.params
        column = "cloud_cover_previous_day1"
        if params["models"] == Model.GFS_GLOBAL and column in params["hourly"].split(","):
            answer = response.json()
            hourly = answer["hourly"]
            hourly[column][0] = -1
            hourly["shortwave_radiation_previous_day1"][0] = -0.5
            hourly["diffuse_radiation_previous_day1"][0] = -111
            return httpx.Response(200, json=answer)
        return response

    day = datetime(2026, 4, 4, tzinfo=UTC)
    report = load_history(
        weather_plant,
        day.date(),
        day,
        access=access_for("", production=False),
        now=clock,
        sleep=refuse_socket,
        transport=recorder([], respond),
        max_calls=24,
        dry_run=False,
    )

    assert report.stopped is None
    assert report.planned == report.stored == report.calls == HostedRun.objects.count() == 24
    assert report.refused == []
    run = HostedRun.objects.get(model=Model.GFS_GLOBAL, kind="fixed_24h")
    assert (run.ghi[0], run.dhi[0]) == (-0.5, -111.0)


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
    ("statuses", "headers", "max_calls", "calls", "stored", "stopped", "minimum_sleeps"),
    [
        ([503], {}, 20, 17, 16, None, [30]),
        ([503, 503, 503], {}, 20, 3, 0, "provider_request_failed", [30, 60]),
        pytest.param([429], {"Retry-After": "120"}, 20, 17, 16, None, [120], id="retry-after"),
        pytest.param([429], {}, 20, 17, 16, None, [900], id="rate-limit-default"),
        ([429], {"Retry-After": "120"}, 16, 16, 15, "call_budget_exceeded", [120]),
        ([200] * 15 + [429], {"Retry-After": "120"}, 16, 16, 15, "call_budget_exceeded", []),
        ([400], {}, 16, 16, 15, None, []),
        ([401], {}, 16, 1, 0, "provider_access_denied", []),
        ([403], {}, 16, 1, 0, "provider_access_denied", []),
    ],
)
def test_history_retries_transient_responses_and_stops_when_continuing_is_unsafe(
    weather_plant: Plant,
    statuses: list[int],
    headers: dict[str, str],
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
        if status is None or status == 200:
            return recorded_history(request)
        return httpx.Response(
            status, headers=headers, json={"error": True, "reason": "No archived run"}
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
    assert all(actual >= minimum for actual, minimum in zip(sleeps, minimum_sleeps, strict=True)), (
        sleeps
    )
    if statuses == [400]:
        assert len(report.refused) == 1
        assert report.refused[0].model == "icon_global"
        assert report.refused[0].reason == "No archived run"
    else:
        assert not report.refused


@pytest.mark.parametrize(
    ("reason", "safe"),
    [
        pytest.param("No data at 35.02.", False, id="trailing-period"),
        pytest.param("No data for 39.01N, 35.02E", False, id="hemispheres"),
        pytest.param("No data near 39.125, 35.125", False, id="snapped-cell"),
        pytest.param("Limit is 30 days", True, id="integer-limit"),
        pytest.param(
            "The requested model run is not available. Model: icon_global, run: 2026-04-02T00:00Z",
            True,
            id="unavailable-run",
        ),
    ],
)
def test_operator_reports_only_safe_refusal_reasons(
    weather_plant: Plant, monkeypatch: pytest.MonkeyPatch, reason: str, safe: bool
) -> None:
    move(weather_plant, 30, 35)
    output = StringIO()
    requests: list[httpx.Request] = []

    def respond(_: httpx.Request) -> httpx.Response:
        status = 400 if len(requests) == 1 else 422
        return httpx.Response(status, json={"error": True, "reason": reason})

    with (
        override_settings(DEBUG=True, PYRACAST_OPENMETEO_API_KEY=""),
        pytest.raises(CommandError, match=r"^provider_refused$") as error,
    ):
        command(weather_plant, monkeypatch, recorder(requests, respond), output, StringIO())

    assert error.value.returncode == 1
    report = json.loads(output.getvalue())
    assert len(requests) == report["calls"] == 2
    reported = reason if safe else "provider_refused"
    assert [refusal["reason"] for refusal in report["refused"]] == [reported]
    if not safe:
        assert reason not in output.getvalue()
        assert reason not in str(error.value)


def test_operator_identifies_a_refused_fixed_lead_that_overlaps_a_named_run(
    weather_plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = StringIO()
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if len(requests) == 1:
            return httpx.Response(400, json={"error": True, "reason": "No archived run"})
        return recorded_history(request)

    with override_settings(DEBUG=True, PYRACAST_OPENMETEO_API_KEY=""):
        command(
            weather_plant,
            monkeypatch,
            recorder(requests, respond),
            output,
            StringIO(),
            "--from",
            "2026-04-02",
            "--until",
            "2026-04-02T00:00Z",
        )

    report = json.loads(output.getvalue())
    assert report["by_kind"] == {"fixed_24h": 12, "fixed_48h": 12, "single_run": 4}
    assert report["refused"] == [
        {
            "model": "icon_global",
            "kind": "fixed_24h",
            "first_hour": "2026-04-02T00:00:00+00:00",
            "reason": "No archived run",
        }
    ]


@pytest.mark.parametrize("code", ["provider_refused", "provider_run_empty"])
def test_operator_stops_without_storage_when_the_first_response_is_unusable(
    weather_plant: Plant, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    from pyracast.hosted_weather.models import HostedRun

    output = StringIO()
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if len(requests) == 1:
            if code == "provider_run_empty":
                return httpx.Response(200, json=empty_run(recorded_history(request).json()))
            return httpx.Response(400, text="Bad Request")
        return recorded_history(request)

    with (
        override_settings(DEBUG=True, PYRACAST_OPENMETEO_API_KEY=""),
        pytest.raises(CommandError, match=f"^{code}$") as error,
    ):
        command(weather_plant, monkeypatch, recorder(requests, respond), output, StringIO())

    assert error.value.returncode == 1
    report = json.loads(output.getvalue())
    assert len(requests) == report["calls"] == 1
    assert report["stopped"] == code
    assert report["refused"] == []
    assert not HostedRun.objects.exists()


@pytest.mark.parametrize(
    ("status", "stopped", "exit_code"),
    [
        (200, None, 0),
        (202, None, 0),
        (203, None, 0),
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
    pyracast_logs: pytest.LogCaptureFixture,
    status: int,
    stopped: str | None,
    exit_code: int,
) -> None:
    from pyracast.hosted_weather.models import HostedRun

    for logger in ("httpx", "httpcore", "pyracast"):
        pyracast_logs.set_level(logging.DEBUG, logger)
    output, progress = StringIO(), StringIO()
    requests: list[httpx.Request] = []
    error_text = ""

    def respond(request: httpx.Request) -> httpx.Response:
        logging.getLogger("pyracast.openmeteo").debug("Paid history request reached the transport")
        if status == 201:
            answer = recorded_history(request).json()
            times = answer["hourly"]["time"]
            times[0] = times[1]
            return httpx.Response(200, json=answer)
        if status == 200 or (status == 400 and len(requests) > 1):
            return recorded_history(request)
        if status in {202, 203}:
            if len(requests) > 1:
                return recorded_history(request)
            reason = (
                "No run at latitude 39.0, longitude 35.0"
                if status == 202
                else "No run for 39, 35.000"
            )
            return httpx.Response(
                400,
                json={"error": True, "reason": reason},
            )
        return httpx.Response(status, json={"error": True, "reason": "No archived run"})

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
    report = json.loads(output.getvalue())
    assert report["stopped"] == stopped
    if status in {202, 203}:
        assert report["refused"][0]["reason"] == "provider_refused"
    cli = output.getvalue() + progress.getvalue() + error_text
    assert all(value not in cli for value in ("apikey", "latitude", "longitude", "39.0", "35.0"))
    with connection.cursor() as cursor:
        cursor.execute("SELECT row_to_json(r)::text FROM hosted_weather_hostedrun r")
        rows = "\n".join(row for (row,) in cursor.fetchall())
    assert DEMO_KEY not in cli + pyracast_logs.text + rows
    assert all(DEMO_KEY not in record.getMessage() for record in pyracast_logs.records)
    assert "***" in pyracast_logs.text
    assert "Paid history request reached the transport" in pyracast_logs.text
    assert "apikey" not in rows


def test_operator_reports_progress_during_a_load_with_fixed_leads(
    weather_plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    output, progress = StringIO(), StringIO()
    requests: list[httpx.Request] = []
    with override_settings(DEBUG=True, PYRACAST_OPENMETEO_API_KEY=""):
        command(
            weather_plant,
            monkeypatch,
            recorder(requests, recorded_history),
            output,
            progress,
            "--from",
            "2026-04-01",
            "--until",
            "2026-04-15T00:00Z",
        )
    report = json.loads(output.getvalue())
    assert report["by_kind"] == {"fixed_24h": 16, "fixed_48h": 16, "single_run": 82}
    assert report["planned"] == report["stored"] == len(requests) == 114
    assert progress.getvalue() == "stored=100 held=0 calls=100\n"


def test_operator_reports_storage_failure_without_database_details(
    weather_plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.hosted_weather import history
    from pyracast.hosted_weather.plan import HistoryItem
    from pyracast.openmeteo.series import ModelSeries, Point

    def fail_insert(
        _item: HistoryItem, _series: ModelSeries, _point: Point, *, version: int = 1
    ) -> str:
        assert version == 1
        raise IntegrityError("Failing row contains the point 39.0, 35.0")

    monkeypatch.setattr(history, "store_series", fail_insert)
    with (
        override_settings(DEBUG=True, PYRACAST_OPENMETEO_API_KEY=""),
        pytest.raises(CommandError, match=r"^storage_failed$") as error,
    ):
        command(
            weather_plant,
            monkeypatch,
            httpx.MockTransport(recorded_history),
            StringIO(),
            StringIO(),
        )
    assert error.value.returncode == 1


def test_history_counts_a_conflicting_insert_after_planning_as_held(weather_plant: Plant) -> None:
    from pyracast.hosted_weather.history import load_history
    from pyracast.hosted_weather.plan import HistoryItem
    from pyracast.hosted_weather.store import store_series

    access = access_for("", production=False)
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if len(requests) == 1:
            run = datetime.fromisoformat(request.url.params["run"]).replace(tzinfo=UTC)
            model = Model(request.url.params["models"])
            window = HourWindow(run, run + timedelta(days=3))
            series = fetch.fetch_run(
                access,
                model,
                POINT,
                run,
                window,
                now=clock,
                transport=httpx.MockTransport(recorded_history),
            )
            assert (
                store_series(HistoryItem(model, "single_run", run, window), series, POINT)
                == "stored"
            )
        return recorded_history(request)

    report = load_history(
        weather_plant,
        FIRST_DAY,
        UNTIL,
        access=access,
        now=clock,
        sleep=refuse_socket,
        transport=recorder(requests, respond),
        max_calls=16,
        dry_run=False,
    )
    assert (report.planned, report.held, report.stored, report.calls) == (16, 1, 15, 16)


def test_history_refuses_to_make_requests_inside_a_transaction(weather_plant: Plant) -> None:
    from pyracast.hosted_weather.history import load_history

    with transaction.atomic(), pytest.raises(TransactionManagementError, match="autocommit"):
        load_history(
            weather_plant,
            FIRST_DAY,
            UNTIL,
            access=access_for("", production=False),
            now=clock,
            sleep=refuse_socket,
            transport=httpx.MockTransport(refuse_socket),
            max_calls=16,
            dry_run=False,
        )


@pytest.mark.parametrize(
    ("case", "pending", "status"),
    [
        ("partial", 1, 200),
        ("partial", 1, 503),
        ("known-gap", 0, 200),
        ("settled", 0, 200),
        ("fixed-lead", 0, 200),
    ],
)
def test_history_only_reloads_a_named_run_awaiting_daylight_values(
    weather_plant: Plant, case: str, pending: int, status: int
) -> None:
    from pyracast.hosted_weather.history import load_history
    from pyracast.hosted_weather.models import HostedRun

    until = datetime(
        2026, 6 if case == "known-gap" else 4, 20 if case == "known-gap" else 4, tzinfo=UTC
    )
    mode = access_for("", production=False)
    fixed = case == "fixed-lead"
    model = Model.ECMWF_AIFS025_SINGLE if case == "known-gap" else Model.ICON_GLOBAL
    fetched = until + timedelta(hours=24 if case == "settled" else 6)
    run_param = until.replace(tzinfo=None).isoformat(timespec="minutes")
    first_stamp = (until + timedelta(hours=1)).replace(tzinfo=None).isoformat(timespec="minutes")

    def partial_response(request: httpx.Request) -> httpx.Response:
        response = recorded_history(request)
        params = request.url.params
        matches = (
            params.get("run") == run_param
            if not fixed
            else params.get("start_hour") == first_stamp
            and params["hourly"].split(",")[0].endswith("1")
        )
        if case == "known-gap" or params["models"] != model or not matches:
            return response
        payload = response.json()
        if fixed:
            payload["hourly"]["direct_normal_irradiance_previous_day1"][12] = None
        else:
            payload["hourly"]["direct_normal_irradiance"][13] = None
        return httpx.Response(200, json=payload)

    load = partial(
        load_history,
        weather_plant,
        until.date(),
        until,
        access=mode,
        sleep=refuse_socket,
        max_calls=30,
    )
    initial = load(
        now=lambda: fetched, transport=httpx.MockTransport(partial_response), dry_run=False
    )
    assert initial.stopped is None
    assert initial.stored == initial.planned > 0
    rows = HostedRun.objects.filter(
        model=model, kind="fixed_24h" if fixed else "single_run", first_hour=until
    )
    first = rows.get()
    assert first.dni[12 if case != "known-gap" else 2] is None
    later = fetched + timedelta(hours=1)
    dry = load(now=lambda: later, transport=httpx.MockTransport(refuse_socket), dry_run=True)
    requests: list[httpx.Request] = []
    transport = recorder(
        requests, recorded_history if status == 200 else lambda _: httpx.Response(status)
    )
    result = load(now=lambda: later, transport=transport, dry_run=False)

    assert len(requests) == pending
    assert dry.planned == result.planned == pending
    assert result.calls == pending
    assert result.stored == (pending if status == 200 else 0)
    assert result.stopped == ("provider_request_failed" if status == 503 else None)
    if pending and status == 200:
        assert requests[0].url.params["run"] == run_param
        second = rows.get(version=2)
        assert second.fetched_at == later
        assert second.dni[12] is not None
        assert rows.get(version=1).pk == first.pk
    else:
        assert rows.get().pk == first.pk


@pytest.mark.parametrize(
    ("dry_run", "run_offset", "first_day", "planned"),
    [
        pytest.param(True, timedelta(days=3), FIRST_DAY, 16, id="dry-run"),
        pytest.param(False, timedelta(days=3), FIRST_DAY, 16, id="load"),
        pytest.param(True, timedelta(hours=6), FIRST_DAY, 16, id="unplanned-cycle"),
        pytest.param(True, timedelta(days=3), FIRST_DAY + timedelta(days=3), 0, id="empty-plan"),
    ],
)
def test_history_ignores_partial_runs_outside_the_plan(
    weather_plant: Plant, dry_run: bool, run_offset: timedelta, first_day: date, planned: int
) -> None:
    from pyracast.hosted_weather.history import load_history
    from pyracast.hosted_weather.plan import HistoryItem
    from pyracast.hosted_weather.store import store_series

    run = UNTIL - run_offset
    window = HourWindow(run, run + timedelta(days=3))
    access = access_for("", production=False)
    model = Model.ICON_GLOBAL

    def partial_outside_plan(request: httpx.Request) -> httpx.Response:
        payload = recorded_history(request).json()
        payload["elevation"] = 45000
        payload["hourly"]["direct_normal_irradiance"][13] = None
        return httpx.Response(200, json=payload)

    series = fetch.fetch_run(
        access,
        model,
        POINT,
        run,
        window,
        now=lambda: run + timedelta(hours=6),
        transport=httpx.MockTransport(partial_outside_plan),
    )
    assert store_series(HistoryItem(model, "single_run", run, window), series, POINT) == "stored"
    requests: list[httpx.Request] = []

    report = load_history(
        weather_plant,
        first_day,
        UNTIL,
        access=access,
        now=lambda: UNTIL + timedelta(days=1),
        sleep=refuse_socket,
        transport=recorder(requests, recorded_history),
        max_calls=30,
        dry_run=dry_run,
    )

    assert report.planned == planned
    assert report.held == 0
    assert report.stopped is None
    assert report.calls == report.stored == len(requests) == (0 if dry_run else report.planned)
