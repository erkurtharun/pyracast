import ast
from datetime import time, timedelta
from pathlib import Path

import pytest
from django.test import Client
from django.utils import timezone

from pyracast.incidents.operations import save_incident
from tests.support.console_records import meter_and_calibration
from tests.support.method_email import prepared_message
from tests.support.method_email import stable_workbook as stable_workbook
from tests.support.method_issues import VERSION, enroll
from tests.support.notification_report_data import report_delivery
from tests.support.notifications import SLOT
from tests.support.plant_operations import publish_snapshot, snapshot_for
from tests.support.series_reads import SeriesReads, local_day

pytestmark = pytest.mark.django_db(transaction=True)


def customer_results(client: Client, path: str) -> tuple[bytes, ...]:
    outcomes = [
        client.get(
            f"{path}/forecast/",
            {
                "date": (SLOT.date() + timedelta(days=offset)).isoformat(),
                "resolution_minutes": size,
            },
        )
        for offset in (-1, 0, 1)
        for size in (30, 60)
    ]
    outcomes += [client.get(f"{path}/days/"), client.get(f"{path}/performance/")]
    assert [response.status_code for response in outcomes] == [200] * len(outcomes)
    assert all(response.json() for response in outcomes)
    return tuple(response.content for response in outcomes)


@pytest.mark.parametrize(
    ("store_shadow_issues", "store_retrospective_issues", "publish_offset"),
    [
        (False, False, None),
        (True, False, None),
        (True, True, None),
        (True, False, 0),
        (True, False, 1),
        (True, False, 2),
    ],
    ids=[
        "existing-reads",
        "shadow-issues",
        "retrospective-issues",
        "published-today",
        "published-tomorrow",
        "published-later",
    ],
)
def test_unpublished_issues_leave_customer_reads_and_prepared_mail_unchanged(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    store_shadow_issues: bool,
    store_retrospective_issues: bool,
    publish_offset: int | None,
    stable_workbook: None,
) -> None:
    if store_shadow_issues:
        from pyracast.plants.models import MethodIssue
    if publish_offset is not None:
        from pyracast.plants.models import PublishedSeries

    system, plant, delivery = report_delivery(monkeypatch)
    meter_and_calibration(system, plant)
    for offset in (-1, 0, 1):
        day = SLOT.date() + timedelta(days=offset)
        publish_snapshot(snapshot_for(system, day, power_kw=0.4))
    save_incident(
        system.member,
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Export limited",
        notes="",
        starts_at=SLOT - timedelta(days=1),
        ends_at=None,
        available_dc_mw=None,
        available_inverter_mw=None,
        available_export_mw=50,
    )
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    client.force_login(system.member)
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}"
    include_mail = publish_offset not in (0, 1)
    before = customer_results(client, path) if publish_offset is None else ()
    mail_before = prepared_message(delivery.pk) if include_mail else b""

    if store_shadow_issues:
        facts = enroll(system, plant, monkeypatch, at=SLOT - timedelta(days=1))
        data = {
            "plant": plant,
            "configuration_id": plant.current_configuration_id,
            "facts": facts,
            "version": VERSION,
            "slot_at": SLOT,
            "issued_at": SLOT,
            "mode": "paid",
            "cutoff_at": SLOT + timedelta(days=1),
        }
        MethodIssue.objects.create(
            **data,
            target_date=SLOT.date() + timedelta(days=1),
            status="issued",
            payloads={"60": {"energy_mwh": 12345}},
            steps=[],
            outage_scenarios={},
        )
        MethodIssue.objects.create(
            **data,
            target_date=SLOT.date() + timedelta(days=2),
            status="too_few_members",
        )
        if store_retrospective_issues:
            read = SeriesReads(system, plant, facts, client)
            today = (SLOT.date() - local_day(0)).days
            for offset in (today - 1, today):
                for clock in (time(8, 50), time(9, 50)):
                    read.retrospective(offset, clock, calculated_at=SLOT)

    if publish_offset is not None:
        PublishedSeries.objects.create(
            plant=plant,
            series=VERSION,
            first_day=SLOT.date() + timedelta(days=publish_offset),
            recorded_at=SLOT,
            actor=system.admin,
            reason="Publish the new series",
        )

    if publish_offset is None:
        assert customer_results(client, path) == before
    if include_mail:
        assert prepared_message(delivery.pk) == mail_before


def test_customer_reads_and_forecast_email_use_only_the_shared_forecast_selector() -> None:
    from pyracast.plants.models import MethodIssue, PlantMethodFacts

    package = Path(__file__).resolve().parents[1] / "src" / "pyracast"
    models = {
        MethodIssue.__name__,
        PlantMethodFacts.__name__,
        "PublishedSeries",
    }
    tables = {"plants_methodissue", "plants_plantmethodfacts", "plants_publishedseries"}
    reverse_relations = {f"{name.lower()}_set" for name in models}
    model_symbols = models | {"MethodIssueOrigin"}
    selectors = {
        "published_series",
        "published_series_by_day",
        "method_day",
        "method_days",
        "day_issue",
        "issue_is_stale",
        "retrospective_days",
    }
    for source in package.rglob("*.py"):
        relative = source.relative_to(package)
        if relative.as_posix() in {"plants/models.py", "trash.py"} or (
            relative.parts[0] == "method_forecasts" or "migrations" in relative.parts
        ):
            continue
        tree = ast.parse(source.read_bytes(), filename=str(relative))
        allowed = {
            "plants/automation.py": {"issued_forecasts", "published_series_by_day"},
            "plants/history.py": {"issued_forecasts", "method_day", "published_series_by_day"},
            "plants/method_outlook.py": {"issued_forecasts", "issue_is_stale", "MethodIssue"},
            "plants/performance.py": {"issued_forecasts", "method_days"},
            "plants/plant_days.py": {"issued_forecasts", "method_days"},
            "plants/issued_forecasts.py": {
                "MethodIssue",
                "MethodIssue.objects",
                "MethodIssueOrigin",
            }
            | selectors,
            "plants/published_series.py": {
                "PublishedSeries",
                "PublishedSeries.objects",
                "published_series_by_day",
            },
            "notifications/models.py": {"MethodIssue"},
            "notifications/preparation.py": {
                "MethodIssue",
                "day_issue",
                "issued_forecasts",
                "published_series_by_day",
            },
            "notifications/report_data.py": {"issued_forecasts"},
            "schema_objects.py": tables,
        }.get(relative.as_posix(), set())
        reads = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.alias):
                imported = node.name.rsplit(".", 1)[-1]
                reads.update({imported} & (model_symbols | selectors | {"issued_forecasts"}))
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                reads.update(
                    {node.module.rsplit(".", 1)[-1]} & {"issued_forecasts", "published_series"}
                )
            elif isinstance(node, ast.Name):
                reads.update({node.id} & model_symbols)
            elif isinstance(node, ast.Attribute):
                reads.update({node.attr} & (model_symbols | reverse_relations))
                if (
                    node.attr == "objects"
                    and isinstance(node.value, ast.Name)
                    and node.value.id in models
                ):
                    reads.add(f"{node.value.id}.objects")
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    reads.update({node.func.id} & selectors)
                elif isinstance(node.func, ast.Attribute):
                    reads.update({node.func.attr} & selectors)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                reads.update(table for table in tables if table in node.value.lower())
        assert not reads - allowed, (relative, reads - allowed)


def test_forecast_email_composition_reads_only_issued_days() -> None:
    notifications = Path(__file__).resolve().parents[1] / "src" / "pyracast" / "notifications"
    composition = {
        "preparation",
        "report_data",
        "presentation",
        "rendering",
        "workbook",
        "mail",
        "reminder_slot",
        "reminder_notice",
    }
    models = {
        "ForecastSnapshot",
        "ForecastResult",
        "ForecastIssuance",
        "CalibrationRun",
        "CalibrationActivation",
        "PublishedSeries",
        "CollectionJob",
    }
    modules = {
        *(
            f"forecasts.{name}"
            for name in (
                "actuals",
                "intraday",
                "projections",
                "history",
                "outlook",
                "selection",
                "sources",
            )
        ),
        *(
            f"plants.{name}"
            for name in (
                "forecast_archive",
                "forecasting",
                "satellite_data",
                "automation",
                "activation",
                "published_series",
            )
        ),
    }
    violations = set()
    for source in notifications.rglob("*.py"):
        relative = source.relative_to(notifications)
        for node in ast.walk(ast.parse(source.read_bytes(), filename=str(relative))):
            if isinstance(node, ast.Name) and source.stem in composition and node.id in models:
                violations.add((relative.as_posix(), node.id))
            if isinstance(node, ast.ImportFrom) and node.module is not None:
                module = node.module.removeprefix("pyracast.")
                if source.stem in composition and module in modules:
                    violations.add((relative.as_posix(), module))
                if module.endswith("issued_forecasts"):
                    violations.update(
                        (relative.as_posix(), name.name)
                        for name in node.names
                        if name.name not in {"Issued", "issued_days"}
                    )
    assert violations == set()
