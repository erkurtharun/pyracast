import json
import re
from base64 import b64decode
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest

from pyracast.incidents.operations import save_incident
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.preparation import prepare_delivery
from pyracast.plants.models import ForecastSeries, Plant, PlantMethodFacts
from tests.support.console_records import meter_and_calibration
from tests.support.domain import NOW, System
from tests.support.method_email import TODAY, TOMORROW, issue, publish
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.notifications import SLOT

pytestmark = pytest.mark.django_db(transaction=True, reset_sequences=True)
GOLDEN = Path(__file__).parent / "fixtures" / "method_email" / "present_email.json"


def _archive(encoded: str) -> dict[str, str]:
    with ZipFile(BytesIO(b64decode(encoded))) as workbook:
        members = {name: workbook.read(name).decode() for name in workbook.namelist()}
    core, removed = re.subn(
        r"<dcterms:(created|modified)\b[^>]*>[^<]*</dcterms:\1>", "", members["docProps/core.xml"]
    )
    assert removed == 2
    members["docProps/core.xml"] = core
    return members


@pytest.mark.parametrize("publication", ["none", "later", "rollback"])
@pytest.mark.parametrize("language", ["en", "tr"])
def test_email_bytes_stay_the_same_when_both_days_use_solcast(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    publication: str,
    language: str,
) -> None:
    system, plant, original, facts = method_email
    meter_and_calibration(system, plant)
    save_incident(
        system.member,
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Grid outage",
        notes="",
        starts_at=NOW - timedelta(hours=1),
        ends_at=None,
        available_dc_mw=None,
        available_inverter_mw=None,
        available_export_mw=50,
    )
    for day in (TODAY, TOMORROW):
        for offset, status, mode in (
            (24, "issued", "paid"),
            (25, "too_few_members", "paid"),
            (26, "issued", "free"),
        ):
            issue(facts, day, SLOT - timedelta(hours=offset), 73, status=status, mode=mode)
    first = SLOT - timedelta(minutes=70)
    first_deadline = first + timedelta(minutes=15)
    second = SLOT + timedelta(hours=6)
    schedule = original.schedule
    schedule.times = ["08:50", "16:00"]
    schedule.save(update_fields=("times",))
    original.delete()
    captured: dict[str, Any] = {}
    for number, slot in enumerate((first, second)):
        if number and publication == "later":
            publish(system, plant, TOMORROW + timedelta(days=1), at=first_deadline)
        elif publication == "rollback" and number == 0:
            publish(system, plant, TODAY, at=NOW)
            publish(system, plant, TODAY, ForecastSeries.SOLCAST, at=NOW + timedelta(hours=1))
        deadline = slot + timedelta(minutes=15)
        delivery = NotificationDelivery.objects.create(
            schedule=schedule,
            binding=original.binding,
            scheduled_for=slot,
            available_at=slot,
            preparation_deadline=deadline,
            language=language,
        )
        assert prepare_delivery(delivery, deadline)
        delivery.refresh_from_db()
        assert getattr(delivery, "method_issue_id", None) is None
        assert delivery.prepared_message is not None
        assert delivery.prepared_at is not None
        message = dict(delivery.prepared_message)
        archive = _archive(message.pop("attachment_base64"))
        captured[slot.isoformat()] = {
            "message": message,
            "workbook": archive,
            "snapshot_id": delivery.snapshot_id,
            "kind": delivery.forecast_kind,
            "complete": delivery.forecast_complete,
            "prepared_at": delivery.prepared_at.isoformat(),
        }
    expected = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert captured == expected[language]
