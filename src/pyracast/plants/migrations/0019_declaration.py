from typing import ClassVar

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

from pyracast.regions.zones import zone_at

DECLARATIONS = ("plantsubmission", "plantconfiguration")


def preflight(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("""
            LOCK TABLE regions_region, regions_regionlocationchangerequest, plants_plant,
                       plants_plantsubmission, plants_plantconfiguration, plants_plantcapacity,
                       plants_plantcapacityrow, plants_plantmethodfacts
                IN SHARE ROW EXCLUSIVE MODE
        """)
        cursor.execute("""
            SELECT 'Plant', plant_id, 'submission has unknown mounting'
            FROM plants_plantsubmission WHERE mounting_type = 'unknown'
            UNION ALL
            SELECT 'Plant', plant_id, 'configuration has unknown mounting'
            FROM plants_plantconfiguration WHERE mounting_type = 'unknown'
            UNION ALL
            SELECT 'Region', id, 'region time zone is unsupported'
            FROM regions_region WHERE timezone <> 'Europe/Istanbul'
            UNION ALL
            SELECT 'Region', region_id, 'pending request time zone is unsupported'
            FROM regions_regionlocationchangerequest
            WHERE status = 'pending' AND timezone <> 'Europe/Istanbul'
            UNION ALL
            SELECT DISTINCT 'Plant', facts.plant_id,
                   'forecast details recorded before the first approved location'
            FROM plants_plantmethodfacts AS facts
            WHERE NOT EXISTS (
                SELECT 1 FROM plants_plantconfiguration AS configuration
                WHERE configuration.plant_id = facts.plant_id
                  AND configuration.created_at <= facts.recorded_at
            )
            UNION ALL
            SELECT DISTINCT 'Plant', facts.plant_id,
                   'forecast details recorded after a location move, before the plant was '
                   'approved there'
            FROM plants_plantmethodfacts AS facts
            JOIN plants_plant AS plant ON plant.id = facts.plant_id
            CROSS JOIN LATERAL (
                SELECT region_revision FROM plants_plantconfiguration AS configuration
                WHERE configuration.plant_id = facts.plant_id
                  AND configuration.created_at <= facts.recorded_at
                ORDER BY configuration.created_at DESC, configuration.revision DESC
                LIMIT 1
            ) AS stamped
            -- A move approved at base revision r takes the region to r + 1, past the stamp.
            WHERE EXISTS (
                SELECT 1 FROM regions_regionlocationchangerequest AS move
                WHERE move.region_id = plant.region_id AND move.status = 'approved'
                  AND move.base_revision >= stamped.region_revision
                  AND (move.reviewed_at IS NULL OR move.reviewed_at <= facts.recorded_at)
            )
            UNION ALL
            SELECT 'Plant', plant.id, 'latest capacity revision needs a dated row'
            FROM plants_plant AS plant
            WHERE NOT EXISTS (
                SELECT 1 FROM plants_plantcapacityrow WHERE capacity_id = (
                    SELECT id FROM plants_plantcapacity WHERE plant_id = plant.id
                    ORDER BY revision DESC LIMIT 1
                )
            )
            ORDER BY 1, 2, 3
        """)
        errors = [f"{kind} {identifier}: {rule}" for kind, identifier, rule in cursor.fetchall()]
        cursor.execute("""
            SELECT id, latitude, longitude, 'region' FROM regions_region
            UNION ALL
            SELECT region_id, latitude, longitude, 'pending request'
            FROM regions_regionlocationchangerequest WHERE status = 'pending'
            ORDER BY 1, 4
        """)
        errors.extend(
            f"Region {identifier}: {kind} point is outside the forecast area"
            for identifier, latitude, longitude, kind in cursor
            if zone_at(latitude, longitude) is None
        )
    if errors:
        raise RuntimeError("Plant declaration cutover refused:\n" + "\n".join(errors))


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("plants", "0018_capacity_only_in_list"),
        ("regions", "0012_independent_approval"),
    ]
    operations: ClassVar[list[Operation]] = [
        migrations.RunPython(preflight, migrations.RunPython.noop),
        *(
            migrations.AddField(
                model_name=model,
                name="production_start",
                field=models.DateField("Production start date", null=True),
            )
            for model in DECLARATIONS
        ),
        *(
            migrations.AddField(
                model_name=model,
                name="eic",
                field=models.CharField("EIC code", max_length=16, blank=True),
            )
            for model in DECLARATIONS
        ),
        *(
            migrations.AddField(
                model_name="plantmethodfacts", name=coordinate, field=models.FloatField(null=True)
            )
            for coordinate in ("latitude", "longitude")
        ),
        migrations.RunSQL(
            [
                """
                WITH production_dates AS (
                    SELECT DISTINCT ON (capacity.plant_id) capacity.plant_id, row.first_day
                    FROM plants_plantcapacity AS capacity
                    JOIN plants_plantcapacityrow AS row ON row.capacity_id = capacity.id
                    ORDER BY capacity.plant_id, capacity.revision DESC, row.first_day
                ),
                updated_submissions AS (
                    UPDATE plants_plantsubmission AS declaration
                    SET production_start = dates.first_day FROM production_dates AS dates
                    WHERE declaration.plant_id = dates.plant_id
                )
                UPDATE plants_plantconfiguration AS declaration
                SET production_start = dates.first_day FROM production_dates AS dates
                WHERE declaration.plant_id = dates.plant_id
                """,
                "ALTER TABLE plants_plantmethodfacts DISABLE TRIGGER plantmethodfacts_immutable",
                """
                UPDATE plants_plantmethodfacts AS facts
                SET latitude = location.latitude, longitude = location.longitude
                FROM plants_plantmethodfacts AS recorded
                CROSS JOIN LATERAL (
                    SELECT latitude, longitude
                    FROM plants_plantconfiguration AS configuration
                    WHERE configuration.plant_id = recorded.plant_id
                      AND configuration.created_at <= recorded.recorded_at
                    ORDER BY configuration.created_at DESC, configuration.revision DESC
                    LIMIT 1
                ) AS location
                WHERE facts.id = recorded.id
                """,
                "SET CONSTRAINTS ALL IMMEDIATE",
                "ALTER TABLE plants_plantmethodfacts ENABLE TRIGGER plantmethodfacts_immutable",
            ],
            migrations.RunSQL.noop,
        ),
        *(
            migrations.AlterField(
                model_name=model,
                name="production_start",
                field=models.DateField("Production start date"),
            )
            for model in DECLARATIONS
        ),
        *(
            migrations.AlterField(
                model_name="plantmethodfacts", name=coordinate, field=models.FloatField()
            )
            for coordinate in ("latitude", "longitude")
        ),
        *(
            migrations.RemoveConstraint(model_name=model, name=f"{model}_{constraint}_chk")
            for model in DECLARATIONS
            for constraint in (
                "angles",
                "surface_tilt_degrees",
                "surface_azimuth_degrees",
                "mounting_type",
            )
        ),
        *(
            migrations.RemoveField(model_name=model, name=field)
            for model in DECLARATIONS
            for field in ("surface_tilt_degrees", "surface_azimuth_degrees")
        ),
        migrations.AlterField(
            model_name="plantsubmission",
            name="mounting_type",
            field=models.CharField(
                choices=[("fixed", "Fixed"), ("tracking", "Single-axis tracking")], max_length=10
            ),
        ),
        migrations.AlterField(
            model_name="plantconfiguration",
            name="mounting_type",
            field=models.CharField(
                "Mounting",
                choices=[("fixed", "Fixed"), ("tracking", "Single-axis tracking")],
                max_length=10,
            ),
        ),
        *(
            migrations.AddConstraint(
                model_name=model,
                constraint=models.CheckConstraint(
                    condition=models.Q(mounting_type__in=["fixed", "tracking"]),
                    name=f"{model}_mounting_type_chk",
                ),
            )
            for model in DECLARATIONS
        ),
    ]
