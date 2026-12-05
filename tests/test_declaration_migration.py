from datetime import date

import pytest
from django.apps.registry import Apps
from django.db import connection

from pyracast.plants.models import (
    Plant,
    PlantCapacity,
    PlantCapacityRow,
    PlantConfiguration,
    PlantMethodFacts,
    PlantSubmission,
)
from pyracast.regions.models import Region, RegionLocationChangeRequest
from tests.support.domain import System
from tests.support.migrations import historical_create, legacy_system, migrate_schema

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = ("plants", "0018_capacity_only_in_list")
TARGET = ("plants", "0019_declaration")
FIRST = date(2025, 10, 23)
PENDING = date(2026, 6, 1)
HISTORY = date(2025, 12, 4)


def capacity(apps: Apps, system: System, plant: Plant, day: date) -> None:
    revision = historical_create(
        apps,
        PlantCapacity,
        plant_id=plant.pk,
        revision=1,
        origin="workspace",
        actor_id=system.member.pk,
        recorded_at=system.binding.validated_at,
    )
    historical_create(
        apps,
        PlantCapacityRow,
        capacity_id=revision.pk,
        entry=1,
        first_day=day,
        dc_capacity_mw=100,
        export_limit_mw=80,
    )


def configured(apps: Apps, system: System, plant: Plant, revision: int, mounting: str) -> int:
    result = historical_create(
        apps,
        PlantConfiguration,
        plant_id=plant.pk,
        region_id=system.region.pk,
        binding_id=system.binding.pk,
        region_revision=system.region.revision,
        revision=revision,
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        timezone=system.region.timezone,
        mounting_type=mounting,
        created_by_id=system.member.pk,
    )
    plant.current_configuration_id = result.pk
    plant.save(update_fields=("current_configuration",))
    return result.pk


def pending(apps: Apps, system: System, mounting: str = "fixed") -> int:
    region = historical_create(
        apps,
        Region,
        tenant_id=system.tenant.pk,
        name="Pending",
        latitude=41,
        longitude=28,
        timezone="Europe/Istanbul",
    )
    plant = historical_create(apps, Plant, region_id=region.pk, name=region.name)
    capacity(apps, system, plant, PENDING)
    historical_create(
        apps,
        PlantSubmission,
        plant_id=plant.pk,
        mounting_type=mounting,
        submitted_by_id=system.member.pk,
    )
    return plant.pk


def test_declaration_upgrade_uses_the_dated_list_and_preserves_forecast_details(leaf: None) -> None:
    apps = migrate_schema(PREVIOUS)
    system = legacy_system(apps)
    plant = historical_create(apps, Plant, region_id=system.region.pk, name="Tracking")
    capacity(apps, system, plant, FIRST)
    configurations = [configured(apps, system, plant, revision, "tracking") for revision in (1, 2)]
    pending_id = pending(apps, system)
    revision = historical_create(
        apps,
        PlantMethodFacts,
        plant_id=plant.pk,
        revision=1,
        recorded_at=system.binding.validated_at,
        altitude_m=812,
        history_from=HISTORY,
        actor_id=system.admin.pk,
        reason="Use the site's recorded history",
    )

    migrated = migrate_schema(TARGET)
    declarations = migrated.get_model("plants", "PlantConfiguration")._default_manager
    assert (
        list(
            declarations.filter(pk__in=configurations)
            .order_by("revision")
            .values_list("production_start", "eic", "mounting_type")
        )
        == [(FIRST, "", "tracking")] * 2
    )
    submissions = migrated.get_model("plants", "PlantSubmission")._default_manager
    assert submissions.values_list("production_start", "eic").get(plant_id=pending_id) == (
        PENDING,
        "",
    )
    facts = migrated.get_model("plants", "PlantMethodFacts")._default_manager
    assert facts.values_list("latitude", "longitude", "altitude_m", "history_from").get(
        pk=revision.pk
    ) == (system.region.latitude, system.region.longitude, 812, HISTORY)


def table_columns(table: str) -> tuple[str, ...]:
    with connection.cursor() as cursor:
        return tuple(
            item.name for item in connection.introspection.get_table_description(cursor, table)
        )


@pytest.mark.parametrize("rule", ["submission", "configuration", "region", "pending request"])
def test_declaration_upgrade_refuses_unsupported_rows_before_changing_the_schema(
    leaf: None, rule: str
) -> None:
    apps = migrate_schema(PREVIOUS)
    system = legacy_system(apps)
    if rule == "submission":
        identifier = pending(apps, system, "unknown")
    elif rule == "configuration":
        plant = historical_create(apps, Plant, region_id=system.region.pk, name="Tracking")
        capacity(apps, system, plant, FIRST)
        configured(apps, system, plant, 1, "unknown")
        configured(apps, system, plant, 2, "tracking")
        identifier = plant.pk
    else:
        identifier = system.region.pk
        if rule == "region":
            system.region.timezone = "Europe/Berlin"
            system.region.deleted_at = system.binding.validated_at
            system.region.save(update_fields=("timezone", "deleted_at"))
        else:
            historical_create(
                apps,
                RegionLocationChangeRequest,
                region_id=system.region.pk,
                requested_by_id=system.member.pk,
                base_revision=1,
                latitude=37.98,
                longitude=23.73,
                timezone="Europe/Athens",
                status="pending",
            )
    tables = ("plants_plantsubmission", "plants_plantconfiguration", "plants_plantmethodfacts")
    initial = {table: table_columns(table) for table in tables}

    with pytest.raises(RuntimeError) as failure:
        migrate_schema(TARGET)
    message = str(failure.value).lower()
    assert str(identifier) in message
    assert rule in message
    assert {table: table_columns(table) for table in tables} == initial
