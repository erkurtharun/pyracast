from datetime import time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.test import Client

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.plants.models import ProductionObservation
from tests.support.api import verified_admin
from tests.support.series_reads import (
    HOUR,
    SeriesReads,
    company_plan,
    local_day,
    plan_day_start,
    retrospective_plan_issue,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.support_visits import open_path

pytestmark = pytest.mark.django_db(transaction=True)


def visit_headers(client: Client, read: SeriesReads) -> dict[str, str]:
    client.post(open_path(read.system.tenant), {"reason": "Compare figures"})
    session = client.get("/api/session/").json()
    visit = session.get("support") or {}
    return {
        "X-Session-Tag": session["session_tag"],
        "X-Support-Visit": str(visit.get("visit_id", 1)),
    }


def answer(
    client: Client, path: str, query: dict[str, str], headers: dict[str, str]
) -> dict[str, Any]:
    response = client.get(path, query, headers=headers)
    assert response.status_code == 200, response.content
    body: dict[str, Any] = response.json()
    body.pop("evaluated_at", None)
    return body


def test_a_visit_sees_the_workspace_administrators_forecast(series_reads: SeriesReads) -> None:
    read = series_reads
    plan = company_plan(read, -1, {12: 18}, priced=True)
    read.issue(-1, issued_at=plan.decision_at, power_mw=10)
    read.issue(-1, issued_at=plan.decision_at + timedelta(minutes=1), power_mw=20)
    retrospective_plan_issue(read, -1, time(8, 50), power_mw=10)
    read.issue(0, power_mw=15)
    read.issue(1, power_mw=12)
    operator, _ = verified_admin()
    headers = visit_headers(operator, read)
    for offset in (-1, 0, 1, 2):
        query = {"date": local_day(offset).isoformat()}
        path = read.path("forecast")
        assert answer(operator, path, query, headers) == answer(read.client, path, query, {})


def test_a_visit_sees_administrator_comparison_costs_and_a_viewer_does_not(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    plan = company_plan(read, -1, {12: 18, 13: 2, 14: 0}, priced=True)
    read.issue(-1, issued_at=plan.decision_at, power_mw=10)
    read.issue(-1, issued_at=plan.decision_at + timedelta(minutes=1), power_mw=20)
    retrospective_plan_issue(read, -1, time(8, 50), power_mw=10)
    read.meter(-1, energy_mwh=8, by_hour={13: 0})
    start = plan_day_start(read, -1)
    ProductionObservation.objects.filter(plant=read.plant, starts_at=start + 14 * HOUR).delete()
    operator, user = verified_admin()
    headers = visit_headers(operator, read)
    day = local_day(-1).isoformat()
    query = {"start_date": day, "end_date": day, "plan_source": "company", "plan_mode": "live"}
    path = read.path("performance")
    operator_answer = answer(operator, path, query, headers)
    administrator = answer(read.client, path, query, {})
    assert operator_answer == administrator
    financial = administrator["plan_comparison"]["financial_scenario"]
    assert financial["status"] == "available"
    assert Decimal(financial["savings"]).is_finite()
    Membership.objects.create(user=user, tenant=read.system.tenant, role=WorkspaceRole.VIEWER)
    viewer = answer(operator, path, query, {})
    assert viewer["plan_comparison"]["financial_scenario"] is None
    for hour in viewer["days"][0]["plan_comparison"]["hours"]:
        assert all(
            hour[key] is None for key in ("plan_cost", "pyracast_cost", "savings", "currency")
        )
