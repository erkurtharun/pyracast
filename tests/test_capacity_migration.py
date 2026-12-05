from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import pytest
from django.apps.registry import Apps
from django.db import connection
from django.utils import timezone

from pyracast.regions.models import Region
from tests.support.domain import System
from tests.support.migrations import (
    historical_create,
    legacy_system,
    migrate,
    migrate_schema,
    reset_to_leaf,
)
from tests.support.plant_capacity import FIRST, FUTURE, HISTORY, MORNING, SECOND

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = ("plants", "0016_configuration_location")
CAPACITY = ("plants", "0017_plant_capacity")
TARGET = ("plants", "0018_capacity_only_in_list")


def historical(apps: Apps, app: str, name: str) -> Any:
    return cast("Any", apps.get_model(app, name))._default_manager


def configured_plant(apps: Apps) -> tuple[System, Any]:
    system = legacy_system(apps)
    plant = apps.get_model("plants", "Plant")._default_manager.create(
        region_id=system.region.pk,
        name="Tracking plant",
    )
    configuration = historical(apps, "plants", "PlantConfiguration").create(
        plant_id=plant.pk,
        binding_id=system.binding.pk,
        region_id=system.region.pk,
        revision=1,
        region_revision=system.region.revision,
        latitude=39,
        longitude=35,
        timezone="Europe/Istanbul",
        mounting_type="tracking",
        dc_capacity_mw=130.48,
        export_limit_mw=100,
        created_by_id=system.member.pk,
    )
    plant.current_configuration_id = configuration.pk
    plant.save(update_fields=("current_configuration",))
    return system, plant


def facts_revision(
    apps: Apps,
    system: System,
    plant_id: int,
    revision: int,
    periods: list[dict[str, Any]],
) -> Any:
    return historical(apps, "plants", "PlantMethodFacts").create(
        plant_id=plant_id,
        revision=revision,
        recorded_at=MORNING - timedelta(days=5 - revision),
        altitude_m=1000,
        history_from=HISTORY,
        actor_id=system.admin.pk,
        reason="Site history",
        facts=[
            {
                "first_day": row["first_day"],
                "dc_mw": row["dc_capacity_mw"],
                "export_limit_mw": row["export_limit_mw"],
            }
            for row in periods
        ],
    )


def declare_pending(apps: Apps, system: System, *, export: float | None) -> int:
    region = historical_create(
        apps,
        Region,
        tenant_id=system.tenant.pk,
        name="Pending plant",
        latitude=41,
        longitude=28,
        timezone="Europe/Istanbul",
    )
    plant = apps.get_model("plants", "Plant")._default_manager.create(
        region_id=region.pk,
        name=region.name,
    )
    historical(apps, "plants", "PlantSubmission").create(
        plant_id=plant.pk,
        mounting_type="fixed",
        submitted_by_id=system.member.pk,
        dc_capacity_mw=50,
        export_limit_mw=export,
    )
    return plant.pk


def test_upgrade_copies_each_dated_list_and_links_existing_issues_and_declarations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    apps = migrate_schema(PREVIOUS)
    try:
        system, plant = configured_plant(apps)
        revisions = [
            facts_revision(apps, system, plant.pk, number, periods)
            for number, periods in enumerate(
                (
                    [FIRST, SECOND],
                    [FIRST, SECOND, FUTURE],
                    [FIRST, SECOND | {"dc_capacity_mw": 130.5}],
                ),
                start=1,
            )
        ]
        latest = revisions[-1]
        historical(apps, "plants", "PlantConfiguration").filter(
            pk=plant.current_configuration_id
        ).update(dc_capacity_mw=130.5)
        slot = MORNING - timedelta(days=15)
        issue = apps.get_model("plants", "MethodIssue")._default_manager.create(
            plant_id=plant.pk,
            configuration_id=plant.current_configuration_id,
            facts_id=revisions[1].pk,
            version="open-blend-v2",
            slot_at=slot,
            reference_at=slot,
            target_date=date(2026, 11, 26),
            cutoff_at=slot + timedelta(days=1),
            issued_at=slot,
            mode="paid",
            status="issued",
            payloads={},
            outage_scenarios={},
            steps=[],
        )
        request = apps.get_model(
            "method_forecasts", "RetrospectiveRequest"
        )._default_manager.create(
            plant_id=plant.pk,
            facts_id=latest.pk,
            actor_id=system.admin.pk,
            first_day=date(2026, 11, 24),
            last_day=date(2026, 11, 24),
            times=["08:40"],
            created_at=MORNING,
        )
        incident = apps.get_model("incidents", "PlantIncident")._default_manager.create(
            plant_id=plant.pk,
            declared_configuration_id=plant.current_configuration_id,
            kind="panels",
            title="Unavailable panels",
            notes="",
            starts_at=MORNING - timedelta(days=2),
            available_dc_mw=60,
            created_by_id=system.member.pk,
            updated_by_id=system.member.pk,
        )
        apps.get_model("incidents", "IncidentRevision")._default_manager.create(
            incident_id=incident.pk,
            revision=1,
            actor_id=system.member.pk,
            snapshot={"declared_configuration_id": plant.current_configuration_id},
        )
        declared_at = datetime(2026, 12, 9, 22, tzinfo=UTC)
        monkeypatch.setattr(timezone, "now", lambda: declared_at)
        pending_id = declare_pending(apps, system, export=40)
        migrate(TARGET)

        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT capacity.revision, capacity.recorded_at, capacity.actor_id, capacity.origin,
                       row.entry, row.first_day, row.export_limit_mw, row.dc_capacity_mw
                  FROM plants_plantcapacity capacity
                  JOIN plants_plantcapacityrow row ON row.capacity_id = capacity.id
                 WHERE capacity.plant_id = %s
                 ORDER BY capacity.revision, row.first_day
                """,
                [plant.pk],
            )
            assert cursor.fetchall() == [
                (
                    facts.revision,
                    facts.recorded_at,
                    facts.actor_id,
                    "system",
                    entry,
                    date.fromisoformat(row["first_day"]),
                    row["export_limit_mw"],
                    row["dc_mw"],
                )
                for facts in revisions
                for entry, row in enumerate(facts.facts, start=1)
            ]
            cursor.execute(
                """
                SELECT issue_capacity.revision, request_capacity.revision
                  FROM plants_methodissue issue
                  JOIN plants_plantcapacity issue_capacity ON issue_capacity.id = issue.capacity_id
                  CROSS JOIN method_forecasts_retrospectiverequest request
                  JOIN plants_plantcapacity request_capacity
                    ON request_capacity.id = request.capacity_id
                 WHERE issue.id = %s AND request.id = %s
                """,
                [issue.pk, request.pk],
            )
            assert cursor.fetchone() == (2, 3)
            cursor.execute(
                """
                SELECT incident.declared_dc_mw,
                       (revision.snapshot->>'declared_dc_mw')::double precision,
                       jsonb_typeof(revision.snapshot->'declared_dc_mw')
                  FROM incidents_plantincident incident
                  JOIN incidents_incidentrevision revision ON revision.incident_id = incident.id
                 WHERE incident.id = %s
                """,
                [incident.pk],
            )
            assert cursor.fetchone() == (130.5, 130.5, "number")
            cursor.execute(
                """
                SELECT capacity.revision, capacity.recorded_at, capacity.origin, row.entry,
                       row.first_day, row.export_limit_mw, row.dc_capacity_mw
                  FROM plants_plantcapacity capacity
                  JOIN plants_plantcapacityrow row ON row.capacity_id = capacity.id
                 WHERE capacity.plant_id = %s
                """,
                [pending_id],
            )
            assert cursor.fetchall() == [(1, declared_at, "system", 1, date(2026, 12, 10), 40, 50)]
    finally:
        reset_to_leaf()


@pytest.mark.parametrize(
    "violation", ["no facts", "different pair", "no limit", "equal rows", "pending pair"]
)
def test_upgrade_refuses_inconsistent_plant_data_without_changing_schema(
    monkeypatch: pytest.MonkeyPatch, violation: str
) -> None:
    apps = migrate_schema(PREVIOUS)
    try:
        system, plant = configured_plant(apps)
        plant_id = plant.pk
        monkeypatch.setattr(timezone, "now", lambda: MORNING)
        if violation != "no facts":
            first = (
                FIRST
                | {
                    "dc_capacity_mw": SECOND["dc_capacity_mw"],
                    "export_limit_mw": SECOND["export_limit_mw"],
                }
                if violation == "equal rows"
                else FIRST
            )
            facts_revision(apps, system, plant.pk, 1, [first, SECOND])
        if violation == "no limit":
            plant_id = declare_pending(apps, system, export=None)
        if violation == "different pair":
            historical(apps, "plants", "PlantConfiguration").filter(
                pk=plant.current_configuration_id
            ).update(export_limit_mw=98)
        rule = ""
        if violation == "pending pair":
            historical(apps, "plants", "PlantSubmission").create(
                plant_id=plant_id,
                mounting_type="fixed",
                base_configuration_id=plant.current_configuration_id,
                submitted_by_id=system.member.pk,
                dc_capacity_mw=131,
                export_limit_mw=100,
            )
            rule = ".*a submission awaiting approval declares other capacity values"
        with pytest.raises(RuntimeError, match=rf"(?is)plant\s+{plant_id}\b{rule}"):
            migrate(CAPACITY)
        with connection.cursor() as cursor:
            assert "plants_plantcapacity" not in connection.introspection.table_names(cursor)
            assert {
                column.name
                for column in connection.introspection.get_table_description(
                    cursor, "plants_plantconfiguration"
                )
            } >= {"export_limit_mw", "dc_capacity_mw"}
            assert {
                column.name
                for column in connection.introspection.get_table_description(
                    cursor, "plants_plantsubmission"
                )
            } >= {"export_limit_mw", "dc_capacity_mw"}
    finally:
        reset_to_leaf()
