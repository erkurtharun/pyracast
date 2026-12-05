from datetime import timedelta

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from pyracast.plants.models import MethodIssue
from tests.support.domain import NOW
from tests.support.migrations import checks, forward, migrate, row_values
from tests.support.series_reads import METHOD, SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = ("plants", "0012_published_series")


def test_the_upgrade_preserves_existing_issued_and_failed_rows_as_live(
    series_reads: SeriesReads,
) -> None:
    migrate(PREVIOUS)
    try:
        apps = MigrationExecutor(connection).loader.project_state([PREVIOUS]).apps
        issues = apps.get_model("plants", "MethodIssue")._default_manager
        common = {
            "plant_id": series_reads.plant.pk,
            "facts_id": series_reads.facts.pk,
            "configuration_id": series_reads.plant.current_configuration_id,
            "version": METHOD,
            "slot_at": NOW,
            "cutoff_at": NOW + timedelta(days=1),
            "issued_at": NOW,
            "mode": "paid",
            "inputs": {"digest": "stored"},
            "diagnostics": {"members": ["gfs", "icon_global"]},
        }
        issued = issues.create(
            **common,
            target_date=local_day(1),
            status="issued",
            payloads={"60": {"energy_mwh": 24}},
            steps=[],
            outage_scenarios={},
        )
        failed = issues.create(**common, target_date=local_day(2), status="too_few_members")
        before = {issue.pk: row_values(issues.filter(pk=issue.pk)) for issue in (issued, failed)}
    finally:
        forward()

    for pk, original in before.items():
        after = row_values(MethodIssue.objects.filter(pk=pk))
        assert "origin" in after
        assert after.pop("origin") == "live"
        assert after.pop("reference_at") == original["slot_at"]
        assert after.pop("stages") is None
        assert after == original
    assert {"methodissue_origin_chk", "methodissue_retrospective_chk"} <= checks(
        "plants_methodissue"
    )


def test_the_upgrade_backfills_the_reference_and_keeps_issue_rows_immutable(
    series_reads: SeriesReads,
) -> None:
    from django.db import IntegrityError, transaction

    previous = ("plants", "0013_method_issue_origin")
    migrate(previous)
    try:
        apps = MigrationExecutor(connection).loader.project_state([previous]).apps
        old = apps.get_model("plants", "MethodIssue")._default_manager.create(
            plant_id=series_reads.plant.pk,
            facts_id=series_reads.facts.pk,
            configuration_id=series_reads.plant.current_configuration_id,
            version=METHOD,
            slot_at=NOW,
            target_date=local_day(1),
            cutoff_at=NOW + timedelta(days=1),
            issued_at=NOW,
            mode="paid",
            inputs={"digest": "stored"},
            status="too_few_members",
        )
    finally:
        forward()
    row = MethodIssue.objects.filter(pk=old.pk)
    assert row.values_list("reference_at", flat=True).get() == NOW
    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        row.update(status="method_error")
    assert row.values_list("status", flat=True).get() == "too_few_members"
    assert "methodissue_reference_chk" in checks("plants_methodissue")
