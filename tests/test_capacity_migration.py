from datetime import UTC, date, datetime, timedelta

import pytest
from django.db import connection
from django.utils import timezone

from pyracast.incidents.operations import save_incident
from pyracast.method_forecasts.models import RetrospectiveRequest
from pyracast.plants.models import Plant, PlantConfiguration
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.sites import submit_site
from tests.support.method_issues import neutral_plant
from tests.support.migrations import forward, migrate
from tests.support.plant_capacity import (
    FIRST,
    FUTURE,
    MORNING,
    SECOND,
    CapacitySite,
    make_capacity_site,
    record_facts,
)
from tests.support.retrospective import held_issue

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = ("plants", "0016_configuration_location")
CAPACITY = ("plants", "0017_plant_capacity")
TARGET = ("plants", "0018_capacity_only_in_list")


def declare_pending(site: CapacitySite, *, export: float | None) -> int:
    region = submit_site(
        site.system.member,
        site.system.tenant.pk,
        PlantParameters(name="Pending plant", dc_capacity_mw=50, export_limit_mw=export),
        latitude=41,
        longitude=28,
        timezone="Europe/Istanbul",
    )
    return Plant.objects.get(region=region).pk


def test_upgrade_copies_each_dated_list_and_links_existing_issues_and_declarations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migrate(PREVIOUS)
    try:
        site = make_capacity_site(monkeypatch, [FIRST, SECOND])
        revisions = [site.facts]
        for number, periods in enumerate(
            ([FIRST, SECOND, FUTURE], [FIRST, SECOND | {"dc_capacity_mw": 130.5}]), start=2
        ):
            revisions.append(
                record_facts(
                    site.system,
                    site.plant,
                    periods,
                    revision=number,
                    recorded_at=site.facts.recorded_at + timedelta(hours=number),
                )
            )
        latest = revisions[-1]
        PlantConfiguration.objects.filter(pk=site.plant.current_configuration_id).update(
            dc_capacity_mw=130.5
        )
        issue = held_issue(revisions[1])
        request = RetrospectiveRequest.objects.create(
            plant=site.plant,
            facts=latest,
            actor=site.system.admin,
            first_day=date(2026, 11, 24),
            last_day=date(2026, 11, 24),
            times=["08:40"],
            created_at=MORNING,
        )
        incident = save_incident(
            site.system.member,
            site.system.tenant.pk,
            site.system.region.pk,
            site.plant.pk,
            kind="panels",
            title="Unavailable panels",
            notes="",
            starts_at=MORNING - timedelta(days=2),
            ends_at=None,
            available_dc_mw=60,
            available_inverter_mw=None,
            available_export_mw=None,
        )
        declared_at = datetime(2026, 12, 9, 22, tzinfo=UTC)
        monkeypatch.setattr(timezone, "now", lambda: declared_at)
        pending_id = declare_pending(site, export=40)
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
                [site.plant.pk],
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
                SELECT incident.declared_dc_mw, revision.snapshot->'declared_dc_mw'
                  FROM incidents_plantincident incident
                  JOIN incidents_incidentrevision revision ON revision.incident_id = incident.id
                 WHERE incident.id = %s
                """,
                [incident.pk],
            )
            assert cursor.fetchone() == (130.5, 130.5)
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
        forward()


@pytest.mark.parametrize("violation", ["no facts", "different pair", "no limit", "equal rows"])
def test_upgrade_refuses_inconsistent_plant_data_without_changing_schema(
    monkeypatch: pytest.MonkeyPatch, violation: str
) -> None:
    migrate(PREVIOUS)
    try:
        if violation == "no facts":
            _, plant = neutral_plant(monkeypatch)
            plant_id = plant.pk
        else:
            same = FIRST | {
                "dc_capacity_mw": SECOND["dc_capacity_mw"],
                "export_limit_mw": SECOND["export_limit_mw"],
            }
            site = make_capacity_site(
                monkeypatch, [same if violation == "equal rows" else FIRST, SECOND]
            )
            plant_id = site.plant.pk
            if violation == "no limit":
                plant_id = declare_pending(site, export=None)
            if violation == "different pair":
                PlantConfiguration.objects.filter(pk=site.plant.current_configuration_id).update(
                    export_limit_mw=98
                )
        with pytest.raises(RuntimeError, match=rf"(?is)plant\s+{plant_id}\b"):
            migrate(CAPACITY)
        with connection.cursor() as cursor:
            assert "plants_plantcapacity" not in connection.introspection.table_names(cursor)
            assert {
                column.name
                for column in connection.introspection.get_table_description(
                    cursor, "plants_plantconfiguration"
                )
            } >= {"export_limit_mw", "dc_capacity_mw"}
    finally:
        forward()
