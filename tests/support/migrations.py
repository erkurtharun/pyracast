from collections.abc import Collection
from datetime import date, datetime
from typing import Any

from django.apps.registry import Apps
from django.core.management.color import no_style
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.db.models import Model, QuerySet

from tests.support.domain import System


def historical_state(*targets: tuple[str, str]) -> Apps:
    return MigrationExecutor(connection).loader.project_state(list(targets)).apps


def legacy_configuration(apps: Apps, system: System) -> tuple[int, int]:
    plant = apps.get_model("plants", "Plant")._default_manager.create(
        region_id=system.region.pk, name="Plant"
    )
    configuration = apps.get_model("plants", "PlantConfiguration")._default_manager.create(
        **{
            "plant_id": plant.pk,
            "region_id": system.region.pk,
            "binding_id": system.binding.pk,
            "created_by_id": system.member.pk,
            "revision": 1,
            "dc_capacity_mw": 130,
            "export_limit_mw": 100,
        }
    )
    plant.current_configuration_id = configuration.pk
    plant.save(update_fields=("current_configuration",))
    return plant.pk, configuration.pk


def record_cutover_facts(plant_id: int, actor_id: int, recorded_at: datetime) -> None:
    location = ("plants", "0016_configuration_location")
    migrate(location)
    facts = historical_state(location).get_model("plants", "PlantMethodFacts")
    facts._default_manager.create(
        **{
            "plant_id": plant_id,
            "revision": 1,
            "altitude_m": 1000,
            "history_from": date(2025, 11, 1),
            "recorded_at": recorded_at,
            "actor_id": actor_id,
            "reason": "Record plant history",
            "facts": [{"first_day": "2025-11-01", "dc_mw": 130, "export_limit_mw": 100}],
        }
    )


def leaf_nodes() -> list[tuple[str, str]]:
    return list(MigrationExecutor(connection).loader.graph.leaf_nodes())


def migrate(*targets: tuple[str, str]) -> None:
    MigrationExecutor(connection).migrate(list(targets))


def row_values(rows: QuerySet[Model], fields: Collection[str] | None = None) -> dict[str, Any]:
    """The one row's values in the columns its table has at the current migration state."""
    with connection.cursor() as cursor:
        present = {
            column.name
            for column in connection.introspection.get_table_description(
                cursor, rows.model._meta.db_table
            )
        }
    names = [
        field.attname
        for field in rows.model._meta.concrete_fields
        if field.column in present and (fields is None or field.attname in fields)
    ]
    return rows.values(*names).get()


def forward() -> None:
    migrate(*leaf_nodes())


def reset_to_leaf() -> None:
    # A transaction the test left open would hold the restore uncommitted; closing discards it.
    connection.close()
    # Rows a failed test left can make a forward migration refuse; teardown deletes them anyway.
    with connection.cursor() as cursor:
        tables = connection.introspection.table_names(cursor)
    recorder = MigrationRecorder.Migration._meta.db_table
    connection.ops.execute_sql_flush(
        connection.ops.sql_flush(
            no_style(), [table for table in tables if table != recorder], allow_cascade=True
        )
    )
    forward()


def constraints(table: str) -> dict[str, Any]:
    with connection.cursor() as cursor:
        return dict(connection.introspection.get_constraints(cursor, table))


def checks(table: str) -> set[str]:
    return {name for name, details in constraints(table).items() if details["check"]}


def triggers() -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "JOIN pg_namespace ns ON ns.oid = c.relnamespace "
            "WHERE ns.nspname = current_schema() AND NOT t.tgisinternal"
        )
        return {name for (name,) in cursor.fetchall()}
