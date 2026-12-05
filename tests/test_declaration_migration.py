from datetime import date, datetime, timedelta

import pytest
from django.apps.registry import Apps
from django.db import connection
from django.db.models import Model
from django.utils import timezone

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
from tests.support.migrations import (
    historical_create,
    historical_rows,
    legacy_system,
    migrate_schema,
)

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = ("plants", "0018_capacity_only_in_list")
TARGET = ("plants", "0019_declaration")
FIRST = date(2025, 10, 23)
OLDER_FIRST = date(2025, 11, 1)
PENDING = date(2026, 6, 1)
HISTORY = date(2025, 12, 4)


def capacity(apps: Apps, system: System, plant: Plant, day: date, number: int = 1) -> None:
    revision = historical_create(
        apps,
        PlantCapacity,
        plant_id=plant.pk,
        revision=number,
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


def approved_move(
    apps: Apps, system: System, point: tuple[float, float], reviewed_at: datetime
) -> None:
    historical_create(
        apps,
        RegionLocationChangeRequest,
        region_id=system.region.pk,
        requested_by_id=system.member.pk,
        base_revision=system.region.revision,
        latitude=point[0],
        longitude=point[1],
        timezone="Europe/Istanbul",
        status="approved",
        reviewed_by_id=system.admin.pk,
        reviewed_at=reviewed_at,
    )


def test_declaration_upgrade_uses_the_latest_capacity_list_and_locations_at_each_revision(
    leaf: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    apps = migrate_schema(PREVIOUS)
    system = legacy_system(apps)
    plant = historical_create(apps, Plant, region_id=system.region.pk, name="Tracking")
    capacity(apps, system, plant, OLDER_FIRST)
    capacity(apps, system, plant, FIRST, number=2)
    pending_id = pending(apps, system)
    configurations = []
    original_point = system.region.latitude, system.region.longitude
    moved_point = 39.9334, 32.8597
    for number, point in enumerate((original_point, moved_point), start=1):
        recorded_at = timezone.now() + timedelta(days=number)
        if number > 1:
            approved_move(apps, system, point, recorded_at - timedelta(hours=1))
        system.region.latitude, system.region.longitude = point
        system.region.revision = number
        system.region.save(update_fields=("latitude", "longitude", "revision"))
        with monkeypatch.context() as clock:
            clock.setattr(timezone, "now", lambda at=recorded_at: at)
            configurations.append(configured(apps, system, plant, number, "tracking"))
        historical_create(
            apps,
            PlantMethodFacts,
            plant_id=plant.pk,
            revision=number,
            recorded_at=recorded_at,
            altitude_m=811 + number,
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
    facts = historical_rows(migrated, PlantMethodFacts).filter(plant_id=plant.pk)
    assert list(
        facts.order_by("revision").values_list(
            "latitude", "longitude", "altitude_m", "history_from"
        )
    ) == [(*original_point, 812, HISTORY), (*moved_point, 813, HISTORY)]


def table_columns(table: str) -> tuple[str, ...]:
    with connection.cursor() as cursor:
        return tuple(
            item.name for item in connection.introspection.get_table_description(cursor, table)
        )


@pytest.mark.parametrize(
    "rule",
    [
        "forecast details recorded before the first approved location",
        "forecast details recorded after a location move, before the plant was approved there",
        "forecast details recorded at the same instant as a location change",
        "region point is outside the forecast area",
        "pending request point is outside the forecast area",
    ],
)
def test_declaration_upgrade_refuses_locations_it_cannot_verify(
    leaf: None, monkeypatch: pytest.MonkeyPatch, rule: str
) -> None:
    apps = migrate_schema(PREVIOUS)
    system = legacy_system(apps)
    region = system.region
    row: Model
    if rule.startswith("forecast"):
        plant = historical_create(apps, Plant, region_id=region.pk, name="Tracking")
        capacity(apps, system, plant, FIRST)
        configuration_id = configured(apps, system, plant, 1, "tracking")
        configuration = historical_rows(apps, PlantConfiguration).get(pk=configuration_id)
        recorded_at = configuration.created_at - timedelta(seconds=1)
        if "move" in rule:
            moved_point = 39.9334, 32.8597
            approved_move(apps, system, moved_point, configuration.created_at + timedelta(hours=1))
            region.latitude, region.longitude = moved_point
            region.revision += 1
            region.save(update_fields=("latitude", "longitude", "revision"))
            recorded_at = configuration.created_at + timedelta(hours=2)
        if "same instant" in rule:
            recorded_at = configuration.created_at + timedelta(hours=1)
            moved_point = 39.9334, 32.8597
            approved_move(apps, system, moved_point, recorded_at)
            region.latitude, region.longitude = moved_point
            region.revision += 1
            region.save(update_fields=("latitude", "longitude", "revision"))
            with monkeypatch.context() as clock:
                clock.setattr(timezone, "now", lambda: recorded_at)
                configured(apps, system, plant, 2, "tracking")
        row = historical_create(
            apps,
            PlantMethodFacts,
            plant_id=plant.pk,
            revision=1,
            recorded_at=recorded_at,
            altitude_m=812,
            history_from=HISTORY,
            actor_id=system.admin.pk,
            reason="Use the site's recorded history",
        )
        subject = f"Plant {plant.pk}"
    elif rule.startswith("region"):
        region.latitude, region.longitude = 40.6401, 22.9444
        region.deleted_at = timezone.now()
        region.save(update_fields=("latitude", "longitude", "deleted_at"))
        row = region
        subject = f"Region {region.pk}"
    else:
        row = historical_create(
            apps,
            RegionLocationChangeRequest,
            region_id=region.pk,
            requested_by_id=system.member.pk,
            base_revision=region.revision,
            latitude=40.6401,
            longitude=22.9444,
            timezone="Europe/Istanbul",
            status="pending",
        )
        subject = f"Region {region.pk}"
    tables = ("plants_plantsubmission", "plants_plantconfiguration", "plants_plantmethodfacts")
    columns = {table: table_columns(table) for table in tables}
    rows = type(row)._base_manager.filter(pk=row.pk)
    stored = rows.values().get()

    with pytest.raises(RuntimeError, match=f"{subject}: {rule}"):
        migrate_schema(TARGET)

    assert {table: table_columns(table) for table in tables} == columns
    assert rows.values().get() == stored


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


@pytest.mark.parametrize("revisions", [0, 2], ids=["absent", "emptied"])
def test_declaration_upgrade_refuses_a_plant_without_a_dated_capacity_row(
    leaf: None, revisions: int
) -> None:
    apps = migrate_schema(PREVIOUS)
    system = legacy_system(apps)
    plant = historical_create(apps, Plant, region_id=system.region.pk, name="Tracking")
    if revisions:
        capacity(apps, system, plant, FIRST)
        historical_create(
            apps,
            PlantCapacity,
            plant_id=plant.pk,
            revision=revisions,
            origin="workspace",
            actor_id=system.member.pk,
            recorded_at=system.binding.validated_at,
        )
    configured(apps, system, plant, 1, "tracking")
    tables = ("plants_plantsubmission", "plants_plantconfiguration", "plants_plantmethodfacts")
    initial = {table: table_columns(table) for table in tables}

    with pytest.raises(
        RuntimeError, match=f"Plant {plant.pk}: latest capacity revision needs a dated row"
    ):
        migrate_schema(TARGET)

    assert {table: table_columns(table) for table in tables} == initial
