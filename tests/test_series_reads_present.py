import json
import os
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from pyracast.metering.models import EpiasConnection
from pyracast.plants.models import MethodIssueStatus
from tests.support.provisional_measurements import acquisition
from tests.support.series_reads import SeriesReads, answers
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)
GOLDEN = Path(__file__).parent / "fixtures" / "series_reads" / "present.json"


def test_unpublished_issues_leave_the_present_answers_unchanged(series_reads: SeriesReads) -> None:
    names = series_reads.seed_readings()
    configuration = series_reads.plant.current_configuration
    assert configuration is not None
    connection = EpiasConnection.objects.create(
        plant=series_reads.plant,
        provider_plant_id=2,
        settlement_plant_id=77,
        eic="EIC",
        name="Plant",
        connected_by=series_reads.system.member,
    )
    acquisition((configuration, connection))
    incident = series_reads.outage()
    revision = incident.revisions.get()
    names["incident_id"] = {incident.pk: "outage"}
    names["revision_id"] = {revision.pk: "outage-revision"}
    names["incident_revision_id"] = names["revision_id"]
    for offset in range(-2, 3):
        issue = series_reads.issue(offset)
        series_reads.issue(offset, mode="free", issued_at=issue.issued_at - timedelta(hours=1))
        series_reads.issue(
            offset,
            status=MethodIssueStatus.MISSING_HOURS,
            issued_at=issue.issued_at - timedelta(hours=2),
        )
    present = answers(series_reads)
    published_contract = "calibration_scope" in present["calibration"]
    scope = present["calibration"].pop("calibration_scope", "forecasts_and_satellite_data")
    assert scope == "forecasts_and_satellite_data"
    for day in (
        *present["forecast"].values(),
        *present["days"]["forecast"],
        *present["comparison"]["forecast"]["days"],
        *present["comparison"]["satellite"]["days"],
    ):
        if published_contract:
            assert day.pop("issue") is None
        else:
            assert "issue" not in day
    normalized = normalize(present, names)
    recorded = json.dumps(normalized, separators=(",", ":"), indent=1) + "\n"
    if os.environ.get("PYRACAST_WRITE_GOLDEN") == "1":
        GOLDEN.parent.mkdir(exist_ok=True)
        GOLDEN.write_text(recorded, "utf-8")
    assert recorded == GOLDEN.read_text("utf-8")


def normalize(value: Any, names: dict[str, dict[int, str]], key: str = "") -> Any:
    if isinstance(value, dict):
        entity_id = {"configuration": "configuration_id", "incident": "incident_id"}.get(key, "id")
        return {
            field: normalize(item, names, entity_id if field == "id" else field)
            for field, item in value.items()
        }
    if isinstance(value, list):
        return [normalize(item, names, key.removesuffix("s")) for item in value]
    if key == "binding_revision" and isinstance(value, str):
        identifier, separator, revision = value.partition(":")
        if separator and identifier.isdecimal() and int(identifier) in names["binding_id"]:
            return f"{names['binding_id'][int(identifier)]}:{revision}"
    if isinstance(value, int) and not isinstance(value, bool) and key in names:
        return names[key].get(value, value)
    return value
