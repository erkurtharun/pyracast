from datetime import datetime, timedelta
from typing import Any

import pytest
from django.db.models import QuerySet
from django.test import Client
from django.utils import timezone

from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.preparation import prepare_delivery
from pyracast.plants import issued_forecasts
from pyracast.plants.models import MethodIssue, Plant, PlantMethodFacts
from tests.support.domain import System
from tests.support.method_email import TOMORROW, issue, publish
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.notifications import SLOT

pytestmark = pytest.mark.django_db(transaction=True)


def hourly(rows: list[dict[str, Any]]) -> list[tuple[datetime, float]]:
    return [(datetime.fromisoformat(row["start"]), row["energy_mwh"]) for row in rows]


def test_forecast_email_and_forecast_read_show_the_same_hourly_issue_for_tomorrow(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    client: Client,
) -> None:
    system, plant, delivery, facts = method_email
    publish(system, plant, TOMORROW)
    selected = issue(facts, TOMORROW, SLOT - timedelta(hours=3), 20)
    bypassed = issue(facts, TOMORROW, SLOT - timedelta(hours=2), 30)
    shared = issued_forecasts._eligible_issues

    def eligible(plant_id: int, known_by: datetime) -> QuerySet[MethodIssue]:
        return shared(plant_id, known_by).exclude(pk=bypassed.pk)

    monkeypatch.setattr(issued_forecasts, "_eligible_issues", eligible)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)

    assert prepare_delivery(delivery, SLOT)
    assert delivery.prepared_message is not None
    email_day = delivery.prepared_message["report_context"]["days"][1]
    client.force_login(system.member)
    response = client.get(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/forecast/",
        {"date": TOMORROW.isoformat(), "resolution_minutes": "60"},
    )

    assert response.status_code == 200
    assert email_day["date"] == TOMORROW.isoformat()
    assert email_day["issue_id"] == selected.pk
    assert selected.payloads is not None
    expected = hourly(selected.payloads["60"]["intervals"])
    assert hourly(email_day["normal"]["intervals"]) == expected
    assert hourly(response.json()["result"]["intervals"]) == expected
