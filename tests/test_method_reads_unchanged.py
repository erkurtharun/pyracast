import ast
import json
from datetime import timedelta
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING
from zipfile import ZipFile, ZipInfo

import pytest
from django.db import transaction
from django.test import Client
from django.utils import timezone
from openpyxl.writer import excel

from pyracast.incidents.operations import save_incident
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.preparation import prepare_delivery
from tests.support.console_records import meter_and_calibration
from tests.support.method_issues import VERSION, enroll
from tests.support.notification_report_data import report_delivery
from tests.support.notifications import SLOT
from tests.support.plant_operations import publish_snapshot, snapshot_for

if TYPE_CHECKING:
    from _typeshed import SizedBuffer

pytestmark = pytest.mark.django_db(transaction=True)


class WorkbookZip(ZipFile):
    def writestr(
        self,
        zinfo_or_arcname: ZipInfo | str,
        data: str | SizedBuffer,
        compress_type: int | None = None,
        compresslevel: int | None = None,
    ) -> None:
        member = (
            ZipInfo(zinfo_or_arcname) if isinstance(zinfo_or_arcname, str) else zinfo_or_arcname
        )
        member.date_time = (2026, 11, 10, 7, 0, 0)
        super().writestr(member, data, compress_type, compresslevel)

    def write(
        self,
        filename: str | PathLike[str],
        arcname: str | PathLike[str] | None = None,
        compress_type: int | None = None,
        compresslevel: int | None = None,
    ) -> None:
        self.writestr(
            ZipInfo.from_file(filename, arcname),
            Path(filename).read_bytes(),
            compress_type,
            compresslevel,
        )


@pytest.fixture
def stable_workbook(monkeypatch: pytest.MonkeyPatch) -> None:
    write_data = excel.ExcelWriter.write_data

    def write(writer: excel.ExcelWriter) -> None:
        writer.workbook.properties.created = SLOT.replace(tzinfo=None)
        writer.workbook.properties.modified = SLOT.replace(tzinfo=None)
        write_data(writer)

    monkeypatch.setattr(excel, "ZipFile", WorkbookZip)
    monkeypatch.setattr(excel.ExcelWriter, "write_data", write)


def customer_results(client: Client, path: str, delivery_id: int) -> tuple[bytes, ...]:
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

    with transaction.atomic():
        delivery = NotificationDelivery.objects.get(pk=delivery_id)
        assert delivery.prepared_message is None
        assert prepare_delivery(delivery, SLOT)
        payload = NotificationDelivery.objects.values_list("prepared_message", flat=True).get(
            pk=delivery_id
        )
        assert payload is not None
        message = json.dumps(payload, sort_keys=True).encode()
        transaction.set_rollback(True)
    return (*(response.content for response in outcomes), message)


@pytest.mark.parametrize(
    "store_shadow_issues", [False, True], ids=["existing-reads", "shadow-issues"]
)
def test_customer_lookups_and_prepared_mail_use_the_same_existing_forecasts(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    store_shadow_issues: bool,
    stable_workbook: None,
) -> None:
    if store_shadow_issues:
        from pyracast.plants.models import MethodIssue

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
    before = customer_results(client, path, delivery.pk)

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

    assert customer_results(client, path, delivery.pk) == before


def test_shadow_issue_records_have_no_customer_readers() -> None:
    from pyracast.plants.models import MethodIssue, PlantMethodFacts

    package = Path(__file__).resolve().parents[1] / "src" / "pyracast"
    names = {MethodIssue.__name__, PlantMethodFacts.__name__}
    for source in package.rglob("*.py"):
        relative = source.relative_to(package)
        if relative.as_posix() in {"plants/models.py", "trash.py"} or (
            relative.parts[0] == "method_forecasts" or "migrations" in relative.parts
        ):
            continue
        tree = ast.parse(source.read_bytes(), filename=str(relative))
        assert not names.intersection(
            name
            for node in ast.walk(tree)
            if isinstance(node, (ast.Name, ast.Attribute, ast.alias))
            for name in [
                node.id
                if isinstance(node, ast.Name)
                else (
                    node.attr if isinstance(node, ast.Attribute) else node.name.rsplit(".", 1)[-1]
                )
            ]
        ), relative
