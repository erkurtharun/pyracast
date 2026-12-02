import ast
from datetime import time, timedelta
from pathlib import Path

import pytest
from django.test import Client
from django.utils import timezone

from pyracast.incidents.operations import save_incident
from tests.support.console_records import meter_and_calibration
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
    ("store_shadow_issues", "store_retrospective_issues"),
    [
        (False, False),
        (True, False),
        (True, True),
    ],
    ids=[
        "existing-reads",
        "shadow-issues",
        "retrospective-issues",
    ],
)
def test_unpublished_issues_leave_customer_reads_unchanged(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    store_shadow_issues: bool,
    store_retrospective_issues: bool,
) -> None:
    if store_shadow_issues:
        from pyracast.plants.models import MethodIssue

    system, plant, _ = report_delivery(monkeypatch)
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
    before = customer_results(client, path)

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

    assert customer_results(client, path) == before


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
        "chosen_days",
        "issue_options",
        "issues_by_id",
        "issued_days",
        "last_issued_at",
        "issue_is_stale",
        "retrospective_days",
    }
    selector_modules = {"issued_forecasts", "issue_choice"}
    for source in package.rglob("*.py"):
        relative = source.relative_to(package)
        if relative.as_posix() in {"plants/models.py", "trash.py"} or (
            relative.parts[0] == "method_forecasts" or "migrations" in relative.parts
        ):
            continue
        tree = ast.parse(source.read_bytes(), filename=str(relative))
        allowed = {
            "plants/history.py": {"issue_choice", "chosen_days"},
            "plants/issue_choice.py": {
                "MethodIssue",
                "issued_forecasts",
                "issue_options",
                "issues_by_id",
                "published_series_by_day",
            },
            "plants/method_outlook.py": {"issued_forecasts", "issue_is_stale", "MethodIssue"},
            "plants/performance.py": {"issue_choice", "chosen_days"},
            "plants/plant_days.py": {"issue_choice", "chosen_days"},
            "plants/update_times.py": {"issued_forecasts", "last_issued_at"},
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
                "issued_days",
                "issued_forecasts",
            },
            "notifications/report_data.py": {"issued_forecasts"},
            "schema_objects.py": tables,
        }.get(relative.as_posix(), set())
        reads = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.alias):
                imported = node.name.rsplit(".", 1)[-1]
                reads.update({imported} & (model_symbols | selectors | selector_modules))
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                reads.update(
                    {node.module.rsplit(".", 1)[-1]} & (selector_modules | {"published_series"})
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


FORECAST_EMAIL_COMPOSITION = {
    "preparation.py",
    "report_data.py",
    "presentation.py",
    "rendering.py",
    "workbook.py",
    "mail.py",
    "reminder_slot.py",
    "overview.py",
    "reminder_notice.py",
    "management/commands/preview_forecast_email.py",
}


def _forecast_email_import_violations(relative: Path, tree: ast.Module) -> set[str]:
    is_composition = relative.as_posix() in FORECAST_EMAIL_COMPOSITION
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
    issued_module = "plants.issued_forecasts"
    allowed_selectors = {f"{issued_module}.Issued", f"{issued_module}.issued_days"}
    if relative.as_posix() == "preparation.py":
        allowed_selectors.add(f"{issued_module}.ISSUE_STALE_AFTER")
    package = ("pyracast", "notifications", *relative.parts[:-1])
    violations = set()
    for node in ast.walk(tree):
        if is_composition:
            if isinstance(node, ast.Name) and node.id in models:
                violations.add(node.id)
            elif isinstance(node, ast.Attribute) and node.attr in models:
                violations.add(node.attr)
            elif isinstance(node, ast.alias) and (name := node.name.rsplit(".", 1)[-1]) in models:
                violations.add(name)

        direct_selector_import = False
        if isinstance(node, ast.Import):
            imports = {alias.name.removeprefix("pyracast.") for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else ()
            if node.module is not None:
                base = (*base, node.module)
            module = ".".join(base)
            imports = {
                name.removeprefix("pyracast.")
                for name in (module, *(f"{module}.{alias.name}" for alias in node.names))
            }
            direct_selector_import = module == f"pyracast.{issued_module}"
        else:
            continue

        if is_composition:
            violations.update(
                name
                for name in imports
                if any(name == module or name.startswith(f"{module}.") for module in modules)
            )
        issued_imports = {
            name
            for name in imports
            if name == issued_module or name.startswith(f"{issued_module}.")
        }
        if direct_selector_import:
            issued_imports -= {issued_module, *allowed_selectors}
        violations.update(issued_imports)
    return violations


def test_forecast_email_composition_reads_only_issued_days() -> None:
    notifications = Path(__file__).resolve().parents[1] / "src" / "pyracast" / "notifications"
    missing = {name for name in FORECAST_EMAIL_COMPOSITION if not (notifications / name).is_file()}
    assert not missing
    for source in notifications.rglob("*.py"):
        relative = source.relative_to(notifications)
        violations = _forecast_email_import_violations(
            relative, ast.parse(source.read_bytes(), filename=str(relative))
        )
        assert not violations, (relative, violations)


def test_forecast_email_composition_detects_forbidden_imports_and_model_references() -> None:
    for source in (
        "from pyracast.forecasts import intraday",
        "import pyracast.forecasts.intraday",
        "from pyracast.plants import issued_forecasts",
        "import pyracast.plants.issued_forecasts",
        "from pyracast.plants.issued_forecasts import method_days",
        "from pyracast.forecasts import models\nmodels.ForecastSnapshot",
        "from pyracast.forecasts.models import ForecastSnapshot as Snapshot",
        "from ..forecasts import intraday",
    ):
        assert _forecast_email_import_violations(Path("preparation.py"), ast.parse(source)), source

    allowed = ast.parse("from ..plants.issued_forecasts import Issued, issued_days")
    assert not _forecast_email_import_violations(Path("preparation.py"), allowed)


def test_notifications_do_not_use_the_customer_forecast_choice() -> None:
    notifications = Path(__file__).resolve().parents[1] / "src" / "pyracast" / "notifications"
    forbidden = {"plants.issue_choice", "forecasts.selection"}
    for source in notifications.rglob("*.py"):
        imports: set[str] = set()
        for node in ast.walk(ast.parse(source.read_bytes(), filename=str(source))):
            if isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            if isinstance(node, ast.ImportFrom) and node.module is not None:
                imports.add(node.module)
                imports.update(f"{node.module}.{alias.name}" for alias in node.names)
        assert not {name.removeprefix("pyracast.") for name in imports} & forbidden, source
