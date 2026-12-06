from datetime import date, timedelta
from typing import Any
from uuid import uuid4

import httpx
import psycopg.errors
import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

from pyracast.background.deadlines import LEASE
from pyracast.forecasts.models import DispatcherStatus
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.plan import DAY, HistoryItem
from pyracast.hosted_weather.rows import RowValues, row_sha256, row_values
from pyracast.metering.models import EpiasCollectionJob, EpiasConnection, OfficialScheduleJob
from pyracast.openmeteo.access import access_for
from pyracast.openmeteo.fetch import fetch_by_lead, fetch_run
from pyracast.openmeteo.series import HourWindow, Model
from pyracast.orchestration.dispatcher import record_dispatch_phase
from pyracast.plants.models import Plant
from tests.support.domain import NOW, System
from tests.support.hosted_weather import FIXED_DAY, POINT, RUN, recorded_history
from tests.support.migrations import (
    checks,
    forward,
    historical_create,
    historical_rows,
    leaf_nodes,
    migrate,
    migrate_schema,
    table_columns,
)
from tests.support.migrations import row_values as saved_values
from tests.support.official_schedule_jobs import JobProvider, manual_mapping
from tests.support.official_schedule_jobs import setup as setup
from tests.support.openmeteo import clock

PREVIOUS = ("hosted_weather", "0001_initial")
BEFORE_BACKGROUND = (
    ("hosted_weather", "0002_hostedrun_version"),
    ("metering", "0011_official_schedule_job_refused_call"),
    ("forecasts", "0011_outage_dispatch_phase"),
    ("plants", "0019_declaration"),
)


@pytest.mark.django_db(transaction=True)
def test_existing_weather_rows_keep_their_data_and_become_version_one() -> None:
    window = HourWindow(RUN, RUN + 3 * DAY)
    model = Model.ICON_GLOBAL
    series = fetch_run(
        access_for("", production=False),
        model,
        POINT,
        RUN,
        window,
        now=clock,
        transport=httpx.MockTransport(recorded_history),
    )
    values = row_values(HistoryItem(model, "single_run", RUN, window), series)
    migrate(PREVIOUS)
    try:
        apps = MigrationExecutor(connection).loader.project_state([PREVIOUS]).apps
        runs = apps.get_model("hosted_weather", "HostedRun")._default_manager
        original = runs.create(**values, sha256=row_sha256(values))
        before = saved_values(runs.filter(pk=original.pk))
    finally:
        forward()

    after = saved_values(HostedRun.objects.filter(pk=original.pk))
    assert after.pop("version") == 1
    assert after == before
    assert "hostedrun_version_chk" in checks("hosted_weather_hostedrun")


def previous_weather() -> tuple[dict[str, Any], ...]:
    access = access_for("", production=False)
    model = Model.ICON_GLOBAL
    named_window = HourWindow(RUN, RUN + 3 * DAY)
    fixed_window = HourWindow(FIXED_DAY, FIXED_DAY + DAY)
    transport = httpx.MockTransport(recorded_history)
    named = row_values(
        HistoryItem(model, "single_run", RUN, named_window),
        fetch_run(access, model, POINT, RUN, named_window, now=clock, transport=transport),
    )
    fixed = row_values(
        HistoryItem(model, "fixed_48h", None, fixed_window),
        fetch_by_lead(access, model, POINT, fixed_window, 2, now=clock, transport=transport),
    )
    newer: RowValues = {**named, "fetched_at": named["fetched_at"] + timedelta(hours=1)}
    return (
        {**fixed, "version": 1, "sha256": row_sha256(fixed)},
        {**named, "version": 1, "sha256": row_sha256(named)},
        {**newer, "version": 2, "sha256": row_sha256(newer)},
    )


@pytest.mark.django_db(transaction=True)
def test_background_upgrade_preserves_acquisitions_and_running_system_state(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _provider = setup
    mapping = manual_mapping(system, plant)
    weather = previous_weather()
    try:
        old = migrate_schema(*BEFORE_BACKGROUND)
        runs = historical_rows(old, HostedRun)
        for values in weather:
            runs.create(**values)
        old_weather = list(runs.order_by("pk").values())

        record_dispatch_phase("retrospective", NOW - timedelta(minutes=1), published=1)
        record_dispatch_phase("retrospective", NOW, "items_failed:2", duration_ms=21, published=3)
        record_dispatch_phase("outage_detection", NOW, published=2)
        heartbeat = historical_rows(old, DispatcherStatus)
        old_heartbeat = heartbeat.values().get(pk="retrospective")
        outage_heartbeat = heartbeat.values().get(pk="outage_detection")

        meter = historical_create(
            old,
            EpiasConnection,
            plant_id=plant.pk,
            provider_plant_id=7,
            eic="40X0000000000001",
            name="Solar plant",
            connected_by_id=system.admin.pk,
        )
        jobs = historical_rows(old, EpiasCollectionJob)
        job_values = {
            "connection_id": meter.pk,
            "plant_id": plant.pk,
            "configuration_id": plant.current_configuration_id,
            "connection_revision": 1,
            "provider_plant": {"id": 7, "eic": meter.eic},
            "scheduled_for": NOW,
            "available_at": NOW,
        }
        initial = jobs.create(target_date=NOW.date() - 2 * DAY, **job_values)
        nightly = jobs.create(
            target_date=NOW.date() - DAY, retry_until=NOW + timedelta(hours=1), **job_values
        )
        leased = jobs.create(
            target_date=NOW.date() - 3 * DAY,
            status="running",
            attempts=1,
            lease_token=uuid4(),
            lease_expires_at=NOW + LEASE,
            **job_values,
        )
        old_jobs = list(jobs.order_by("pk").values())
        market = historical_create(
            old,
            OfficialScheduleJob,
            mapping_id=mapping.pk,
            target_date=NOW.date() - DAY,
            available_at=NOW + timedelta(hours=6),
            provider_pause_until=NOW + timedelta(hours=4),
            retry_until=NOW + timedelta(hours=9),
            attempts=2,
            automatic_returns=2,
            last_error="epias_provider_failure",
            last_call="plan",
            last_call_status="429",
        )
        old_market = historical_rows(old, OfficialScheduleJob).values().get(pk=market.pk)

        forward()
        assert list(HostedRun.objects.order_by("pk").values()) == old_weather
        assert OfficialScheduleJob.objects.values().get(pk=market.pk) == old_market
        assert DispatcherStatus.objects.values().get(pk="outage_detection") == outage_heartbeat

        new_heartbeat = {**old_heartbeat, "phase": "background"}
        migrated_heartbeat = DispatcherStatus.objects.filter(pk="background").values().first()
        rejected_phases: dict[str, str | None] = {}
        for phase in ("reconcile", "background"):
            try:
                with transaction.atomic():
                    record_dispatch_phase(phase, NOW, "items_failed:2", duration_ms=21, published=3)
            except IntegrityError as error:
                cause = error.__cause__
                if not isinstance(cause, psycopg.errors.CheckViolation):
                    raise
                if cause.diag.constraint_name != "dispatcherstatus_phase_chk":
                    raise
                rejected_phases[phase] = cause.diag.constraint_name
        assert rejected_phases == {}
        assert migrated_heartbeat == new_heartbeat
        assert DispatcherStatus.objects.values().get(pk="background") == new_heartbeat
        assert not DispatcherStatus.objects.filter(pk="retrospective").exists()
        assert DispatcherStatus.objects.get(pk="reconcile").succeeded_at is None

        assert {"background", "dispatched_at"} <= set(table_columns("metering_epiascollectionjob"))
        classifications = {initial.pk: True, nightly.pk: False, leased.pk: True}
        expected_jobs = [
            {**job, "background": classifications[job["id"]], "dispatched_at": None}
            for job in old_jobs
        ]
        assert list(EpiasCollectionJob.objects.order_by("pk").values()) == expected_jobs

        forward()
        assert DispatcherStatus.objects.values().get(pk="background") == new_heartbeat
        assert list(EpiasCollectionJob.objects.order_by("pk").values()) == expected_jobs

        old = migrate_schema(*BEFORE_BACKGROUND)
        legacy_heartbeat = historical_rows(old, DispatcherStatus)
        assert legacy_heartbeat.values().get(pk="retrospective") == old_heartbeat
        assert not legacy_heartbeat.filter(pk__in=("reconcile", "background")).exists()
        forward()
        assert DispatcherStatus.objects.values().get(pk="background") == new_heartbeat
        assert not DispatcherStatus.objects.filter(pk="reconcile").exists()
        assert list(HostedRun.objects.order_by("pk").values()) == old_weather
        assert list(EpiasCollectionJob.objects.order_by("pk").values()) == expected_jobs
        assert OfficialScheduleJob.objects.values().get(pk=market.pk) == old_market
    finally:
        forward()


@pytest.mark.django_db(transaction=True)
def test_history_upgrade_seeds_limits_and_enforces_open_load_and_month_uniqueness(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    _system, plant, _provider = setup
    try:
        migrate(*BEFORE_BACKGROUND)
        forward()
        with connection.cursor() as cursor:
            tables = set(connection.introspection.table_names(cursor))
        assert {
            "hosted_weather_weatherhistoryload",
            "hosted_weather_weatherhistoryhold",
            "hosted_weather_weatherhistoryallowance",
            "hosted_weather_weatherhistorysettings",
            "hosted_weather_hostedrunabsence",
        } <= tables
        current = MigrationExecutor(connection).loader.project_state(leaf_nodes()).apps
        settings = current.get_model("hosted_weather", "WeatherHistorySettings")._default_manager
        holds = current.get_model("hosted_weather", "WeatherHistoryHold")._default_manager
        allowances = current.get_model("hosted_weather", "WeatherHistoryAllowance")._default_manager
        loads = current.get_model("hosted_weather", "WeatherHistoryLoad")._default_manager
        assert settings.values_list("calls_per_load", "calls_per_month").get() == (2500, 10000)
        assert holds.values_list("until", "access_refused").get() == (None, False)
        assert not allowances.exists()
        assert not loads.exists()
        assert (
            Plant.objects.values_list("last_background_served_at", flat=True).get(pk=plant.pk)
            is None
        )

        month = date(2026, 11, 1)
        allowance = allowances.create(month=month)
        assert allowance.calls == 0
        with pytest.raises(IntegrityError) as duplicate_month, transaction.atomic():
            allowances.create(month=month)
        assert isinstance(duplicate_month.value.__cause__, psycopg.errors.UniqueViolation)
        assert allowances.create(month=date(2026, 12, 1)).calls == 0

        load_values = {
            "plant_id": plant.pk,
            "region_revision": plant.region.revision,
            "latitude": plant.region.latitude,
            "longitude": plant.region.longitude,
            "mode": "paid",
            "first_day": NOW.date() - DAY,
            "until": NOW,
            "created_at": NOW,
            "planned": 1,
        }
        load = loads.create(**load_values)
        assert (load.status, load.calls, load.failures, load.attempts) == ("queued", 0, 0, 0)
        assert (load.dispatched_at, load.lease_token, load.lease_expires_at) == (None, None, None)
        with pytest.raises(IntegrityError) as duplicate_load, transaction.atomic():
            loads.create(**load_values)
        assert isinstance(duplicate_load.value.__cause__, psycopg.errors.UniqueViolation)

        loads.filter(pk=load.pk).update(status="finished", finished_at=NOW)
        assert loads.create(**load_values).pk != load.pk
    finally:
        forward()
