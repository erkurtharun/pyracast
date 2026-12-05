import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import UTC, date, datetime, time, timedelta
from io import StringIO
from threading import Event
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from django.conf import LazySettings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connections, transaction
from django.utils import timezone

from tests.support.method_issues import (
    HISTORY_FROM,
    enroll,
    fake_version,
    neutral_plant,
    pending_slot,
    recorded_access,
    weather_transport,
)
from tests.support.method_issues import (
    LIVE_SLOT as SLOT,
)

pytestmark = pytest.mark.django_db(transaction=True)

CAPACITY = ("2025-11-01:92:70", "2026-11-30:100:76")


def test_setting_method_facts_refuses_capacity_periods(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = neutral_plant(monkeypatch)
    with pytest.raises(CommandError, match="unrecognized arguments: --facts"):
        call_command(
            "set_method_facts",
            "--username",
            system.admin.username,
            "--plant-id",
            str(plant.pk),
            "--altitude-m",
            "1000",
            "--history-from",
            HISTORY_FROM.isoformat(),
            "--reason",
            "Set the history date",
            "--facts",
            CAPACITY[0],
            stdout=StringIO(),
        )


def test_configuring_existing_technical_details_refuses_capacity_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    with pytest.raises(
        CommandError,
        match=r"capacity changes are made in the plant's capacity list\.",
    ):
        call_command(
            "configure_plant",
            "--username",
            system.member.username,
            "--region-id",
            str(system.region.pk),
            "--plant-id",
            str(plant.pk),
            "--name",
            "Plant",
            "--dc-capacity-mw",
            "5",
            stdout=StringIO(),
        )


@pytest.mark.parametrize(
    ("values", "history_from", "message"),
    [
        (("2026-11-30:100:76", "2025-11-01:92:70"), HISTORY_FROM, None),
        (("2025-11-01:0:70",), HISTORY_FROM, None),
        (("2025-11-01:92:-1",), HISTORY_FROM, None),
        (("2025-11-01:nan:70",), HISTORY_FROM, None),
        (("2025-11-01:92:inf",), HISTORY_FROM, None),
        (("2025-11-02:92:70",), HISTORY_FROM, None),
        pytest.param(
            CAPACITY, date(2026, 11, 29), "History cannot start in the future.", id="future-history"
        ),
    ],
)
def test_enrolment_requires_ordered_positive_capacity_from_the_history_start(
    monkeypatch: pytest.MonkeyPatch,
    values: tuple[str, ...],
    history_from: date,
    message: str | None,
) -> None:
    from pyracast.plants.models import PlantMethodFacts

    system, plant = neutral_plant(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    with pytest.raises(CommandError, match=message) as error:
        call_command(
            "set_method_facts",
            "--username",
            system.admin.username,
            "--plant-id",
            str(plant.pk),
            "--altitude-m",
            "1000",
            "--history-from",
            history_from.isoformat(),
            "--reason",
            "Dated capacities",
            *[part for value in values for part in ("--facts", value)],
        )
    assert error.value.returncode == 2
    assert not PlantMethodFacts.objects.filter(plant=plant).exists()


def test_only_platform_administrators_can_enrol_a_plant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import PlantMethodFacts

    system, plant = neutral_plant(monkeypatch)
    local_day = date(2026, 11, 29)
    monkeypatch.setattr(timezone, "now", lambda: SLOT.replace(hour=22))
    output = StringIO()
    args = (
        "--plant-id",
        str(plant.pk),
        "--altitude-m",
        "1000",
        "--history-from",
        local_day.isoformat(),
        "--reason",
        "Dated capacities",
        "--facts",
        CAPACITY[0],
        "--facts",
        CAPACITY[1],
    )
    with pytest.raises(CommandError) as error:
        call_command("set_method_facts", "--username", system.member.username, *args, stdout=output)
    assert error.value.returncode == 2
    assert not PlantMethodFacts.objects.filter(plant=plant).exists()

    call_command("set_method_facts", "--username", system.admin.username, *args, stdout=output)
    stored = PlantMethodFacts.objects.get(plant=plant)
    assert stored.altitude_m == 1000
    assert stored.history_from == local_day
    assert stored.revision == 1
    assert stored.actor_id == system.admin.pk
    assert str(stored.pk) in output.getvalue()
    call_command("set_method_facts", "--username", system.admin.username, *args, stdout=output)
    assert list(
        PlantMethodFacts.objects.filter(plant=plant)
        .order_by("revision")
        .values_list("revision", flat=True)
    ) == [1, 2]


def test_status_replays_the_same_inputs_after_another_run_is_stored(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.hosted_weather.models import HostedRun
    from pyracast.method_forecasts.assemble import canonical_json
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    received = fake_version(monkeypatch)
    weather_transport(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)
    deliver_method_issue(job.pk)

    flags = ("--username", system.admin.username, "--plant-id", str(plant.pk))
    output = StringIO()
    call_command("forecast_method_status", *flags, stdout=output)
    report = json.loads(output.getvalue())
    assert set(report) == {"facts_revision", "slots"}
    assert report["facts_revision"] == 1
    assert report["slots"][0]["attempts"] == 0
    assert len(report["slots"][0]["checks"]) == 1
    assert len(report["slots"][0]["issues"]) == 3
    assert {row["status"] for row in report["slots"][0]["issues"]} == {"issued"}
    assert {row["origin"] for row in report["slots"][0]["issues"]} == {"live"}

    day = SLOT.date()
    target_days = [[day.isoformat()], [(day + timedelta(days=i)).isoformat() for i in (1, 2)]]
    method_inputs = {
        tuple(target.isoformat() for target in inputs.target_days): json.loads(
            canonical_json(asdict(inputs))
        )
        for inputs in received
    }

    def export(expected_digests: tuple[bool, bool]) -> dict[str, object]:
        stream = StringIO()
        call_command(
            "forecast_method_status", *flags, "--export-inputs", SLOT.isoformat(), stdout=stream
        )
        replay = json.loads(stream.getvalue())
        assert replay["digests_equal"] is all(expected_digests)
        assert [call["target_days"] for call in replay["calls"]] == target_days
        for call, expected in zip(replay["calls"], expected_digests, strict=True):
            assert call["digests_equal"] is expected
        assert all(call["inputs"]["slot_at"] == SLOT.isoformat() for call in replay["calls"])
        assert [call["inputs"] for call in replay["calls"]] == [
            method_inputs[tuple(days)] for days in target_days
        ]
        return dict(replay)

    before = export((True, True))
    later = SLOT + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: later)
    HostedRun.objects.create(
        model="icon_global",
        kind="fixed_24h",
        first_hour=datetime.combine(HISTORY_FROM, time.min, UTC),
        hour_count=24,
        latitude=39,
        longitude=35,
        mode="paid",
        cell_latitude=39,
        cell_longitude=35,
        elevation_m=1000,
        ghi=[400.0] * 24,
        dni=[500.0] * 24,
        dhi=[100.0] * 24,
        temperature_2m=[15.0] * 24,
        wind_speed_10m=[2.0] * 24,
        request={},
        fetched_at=SLOT - timedelta(minutes=1),
        sha256="f" * 64,
    )
    deliver_method_issue(pending_slot(plant, later).pk)
    assert export((True, True)) == before
    same_day = MethodIssue.objects.get(plant=plant, slot_at=SLOT, target_date=day, origin="live")
    same_day.inputs["history_sha256"] = "0" * 64
    with transaction.atomic():
        MethodIssue.objects.filter(pk=same_day.pk).delete()
        same_day.save(force_insert=True)
    export((False, True))


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--days", "1"), "--days requires --arrivals"),
        (("--arrivals", "--days", "0"), "between 1 and 92"),
        (("--arrivals", "--days", "93"), "between 1 and 92"),
        (("--arrivals", "--export-inputs", SLOT.isoformat()), "cannot be combined"),
        (("--arrivals", "--retrospective", "trial"), "cannot be combined"),
    ],
)
def test_arrivals_refuses_invalid_options(
    monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...], message: str
) -> None:
    system, plant = neutral_plant(monkeypatch)
    with pytest.raises(CommandError, match=message) as error:
        call_command(
            "forecast_method_status",
            "--username",
            system.admin.username,
            "--plant-id",
            str(plant.pk),
            *args,
        )
    assert error.value.returncode == 2


@pytest.mark.parametrize(("minute", "last_day"), [(24, "2026-12-02"), (25, "2026-12-03")])
def test_arrivals_reports_only_completed_mornings(
    monkeypatch: pytest.MonkeyPatch, minute: int, last_day: str
) -> None:
    system, plant = neutral_plant(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 3, 9, minute, tzinfo=UTC))
    output = StringIO()
    call_command(
        "forecast_method_status",
        "--username",
        system.admin.username,
        "--plant-id",
        str(plant.pk),
        "--arrivals",
        "--days",
        "1",
        stdout=output,
    )
    result = json.loads(output.getvalue())
    assert result["mornings"]["last"].startswith(last_day)
    assert result["mornings"]["days"] == 1
    assert result["mornings"]["with_job"] == 0


@pytest.mark.parametrize("current_zone", ["Europe/Istanbul", "America/Los_Angeles"])
def test_arrivals_counts_checks_and_horizon_recovery(
    monkeypatch: pytest.MonkeyPatch, current_zone: str
) -> None:
    from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob

    system, plant = neutral_plant(monkeypatch)
    system.region.timezone = current_zone
    system.region.save(update_fields=("timezone",))
    reference = datetime(2026, 12, 3, 5, 40, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: reference.replace(hour=9, minute=25))
    job = MethodSlotJob.objects.create(plant=plant, slot_at=reference, available_at=reference)
    for minutes, outcome in ((0, "partial"), (10, "complete")):
        at = reference + timedelta(minutes=minutes)
        MethodCheck.objects.create(
            job=job,
            check_at=at,
            started_at=at,
            finished_at=at,
            runs=[
                {
                    "member": "icon_global",
                    "run": datetime(2026, 12, 3, tzinfo=UTC).isoformat(),
                    "day": "2026-12-04",
                    "outcome": outcome,
                    "version": 1,
                    "requested": True,
                },
                {
                    "member": "icon_global",
                    "run": datetime(2026, 12, 1, tzinfo=UTC).isoformat(),
                    "day": "2026-12-04",
                    "outcome": "complete",
                    "version": 1,
                    "requested": False,
                },
            ],
            issued=[],
            late_days=[],
            meter_day_complete=False,
        )
    output = StringIO()
    call_command(
        "forecast_method_status",
        "--username",
        system.admin.username,
        "--plant-id",
        str(plant.pk),
        "--arrivals",
        "--days",
        "1",
        stdout=output,
    )
    gate = json.loads(output.getvalue())["members"]["icon_global"]["gate"]
    assert gate["requests"] == {"count": 2, "of_checks": 2}
    assert gate["outcomes"]["partial"] == 1
    assert gate["outcomes"]["complete"] == 1
    assert gate["horizons"]["tomorrow"]["of"] == 1
    assert gate["horizons"]["tomorrow"]["complete_at"]["05:50"] == 1


def test_arrivals_summary_reads_only_four_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    from django.test.utils import CaptureQueriesContext

    from pyracast.orchestration.forecast_arrivals import arrivals

    _, plant = neutral_plant(monkeypatch)
    plant = type(plant).objects.select_related("region").get(pk=plant.pk)
    now = datetime(2026, 12, 3, 9, 25, tzinfo=UTC)
    with CaptureQueriesContext(connections["default"]) as captured:
        arrivals(plant, 30, now)
    assert len(captured) == 4
    assert all("hosted_weather_hostedrun" not in query["sql"] for query in captured)


def test_arrivals_horizon_buckets_are_disjoint(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob
    from pyracast.orchestration.forecast_arrivals import arrivals

    _, plant = neutral_plant(monkeypatch)
    plant = type(plant).objects.select_related("region").get(pk=plant.pk)
    latest = datetime(2026, 12, 3, 5, 40, tzinfo=UTC)
    scenarios = (
        ((0, "held"),),
        ((0, "partial"), (10, "complete")),
        ((0, "empty"), (195, "empty")),
        ((0, "key_refused"),),
        ((0, "permanent_gap"),),
    )
    for offset, scenario in enumerate(scenarios):
        reference = latest - timedelta(days=offset)
        job = MethodSlotJob.objects.create(plant=plant, slot_at=reference, available_at=reference)
        run = reference.replace(hour=0, minute=0).isoformat()
        day = (reference.date() + timedelta(days=1)).isoformat()
        for minute, outcome in scenario:
            at = reference + timedelta(minutes=minute)
            MethodCheck.objects.create(
                job=job,
                check_at=at,
                started_at=at,
                finished_at=at,
                runs=[
                    {
                        "member": "icon_global",
                        "run": run,
                        "day": day,
                        "outcome": outcome,
                        "version": None,
                        "requested": outcome != "held",
                    }
                ],
                issued=[],
                late_days=[],
                meter_day_complete=False,
            )
    result = cast(dict[str, Any], arrivals(plant, 5, latest.replace(hour=9, minute=25)))
    horizon = result["members"]["icon_global"]["gate"]["horizons"]["tomorrow"]
    assert horizon["held_at_first_check"] == 1
    assert horizon["complete_at"]["05:50"] == 1
    assert horizon["missing_at_last_check"] == 2
    assert horizon["not_observed"] == 1
    assert (
        horizon["of"]
        == (
            horizon["held_at_first_check"]
            + sum(horizon["complete_at"].values())
            + horizon["missing_at_last_check"]
            + horizon["not_observed"]
        )
        == 5
    )


def test_status_refuses_invalid_arguments_and_has_an_empty_initial_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    scope = ("--username", system.admin.username, "--plant-id", str(plant.pk))
    for args, message in (
        (("--slots", "0"), "positive"),
        (("--export-inputs", "2026-11-28T06:50"), "UTC offset"),
        (("--export-inputs", SLOT.isoformat()), "No replayable inputs"),
    ):
        with pytest.raises(CommandError, match=message):
            call_command("forecast_method_status", *scope, *args)
    with pytest.raises(CommandError, match="not found"):
        call_command(
            "forecast_method_status",
            "--username",
            system.admin.username,
            "--plant-id",
            str(plant.pk + 1),
        )
    with pytest.raises(CommandError, match="platform administrator"):
        call_command(
            "forecast_method_status",
            "--username",
            system.member.username,
            "--plant-id",
            str(plant.pk),
        )
    output = StringIO()
    call_command("forecast_method_status", *scope, stdout=output)

    from pyracast.plants.models import PublishedSeries

    today = SLOT.astimezone(ZoneInfo(system.region.timezone)).date()
    empty = json.loads(output.getvalue())
    first_day = today + timedelta(days=1)
    PublishedSeries.objects.create(
        plant=plant,
        first_day=first_day,
        series="open-blend-v2",
        recorded_at=SLOT,
        actor=system.admin,
        reason="Use the method forecast",
    )
    output = StringIO()
    call_command("forecast_method_status", *scope, stdout=output)
    assert empty == json.loads(output.getvalue()) == {"facts_revision": None, "slots": []}


def test_enrolment_refuses_invalid_facts_and_a_plant_trashed_after_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.operator import capacity_facts, store_facts
    from pyracast.trash import trash_region

    system, plant = neutral_plant(monkeypatch)
    facts = capacity_facts(list(CAPACITY), HISTORY_FROM)
    for altitude, reason, message in (
        (float("nan"), "Dated capacity", "altitude"),
        (1000.0, " ", "reason"),
    ):
        with pytest.raises(CommandError, match=message):
            store_facts(system.admin, plant, altitude, HISTORY_FROM, facts, reason)
    with pytest.raises(CommandError, match="date order"):
        capacity_facts([], HISTORY_FROM)
    trash_region(system.member, system.tenant.pk, system.region.pk)
    with pytest.raises(CommandError, match="no longer active"):
        store_facts(system.admin, plant, 1000, HISTORY_FROM, facts, "Dated capacity")


def test_enrolment_refuses_a_busy_plant_and_surfaces_other_database_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts.models import Tenant
    from pyracast.method_forecasts.operator import capacity_facts, store_facts

    system, plant = neutral_plant(monkeypatch)
    facts = capacity_facts(list(CAPACITY), HISTORY_FROM)
    locked, release = Event(), Event()

    def hold_workspace() -> None:
        try:
            with transaction.atomic():
                Tenant.objects.select_for_update().get(pk=system.tenant.pk)
                locked.set()
                assert release.wait(timeout=5)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as workers:
        holder = workers.submit(hold_workspace)
        try:
            assert locked.wait(timeout=5)
            with pytest.raises(CommandError, match="busy") as error:
                store_facts(system.admin, plant, 1000, HISTORY_FROM, facts, "Dated capacity")
            assert error.value.returncode == 2
        finally:
            release.set()
        holder.result(timeout=5)

    def connection_lost(**kwargs: object) -> None:
        raise OperationalError("Connection failed")

    monkeypatch.setattr(Tenant.objects, "select_for_update", connection_lost)
    with pytest.raises(OperationalError, match="Connection failed"):
        store_facts(system.admin, plant, 1000, HISTORY_FROM, facts, "Dated capacity")


def test_the_registry_is_the_method_package_and_forecast_delegates_to_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.forecast_method import method
    from pyracast.forecast_method.contract import MethodInput, MethodOutput, PlantFacts, Site
    from pyracast.method_forecasts import issue

    inputs = MethodInput(
        PlantFacts(Site(39, 35, 1000), "Europe/Istanbul", ()), SLOT, (), (), (), ()
    )

    def forecast(version: str, received: MethodInput) -> MethodOutput:
        assert received == inputs
        return MethodOutput(version, ())

    monkeypatch.setattr(method, "forecast", forecast)
    assert issue.VERSIONS is method.VERSIONS
    assert tuple(issue.VERSIONS) == ("open-blend-v2",)
    assert issue.forecast("open-blend-v2", inputs) == MethodOutput("open-blend-v2", ())
