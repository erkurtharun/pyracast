from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from typing import Any, cast

import pytest
from django.contrib.auth.models import User
from django.db import close_old_connections, connection
from django.test import Client

from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.plants.models import PlantProductionPlan, PlantProductionPlanHour
from pyracast.regions.models import Region
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)

RATES = {
    "shortfall_cost_per_mwh": "18.12",
    "surplus_cost_per_mwh": "-4.25",
    "currency": "TRY",
}


def plan(**hour: str) -> dict[str, Any]:
    return {
        "target_date": "2026-11-08",
        "decision_at": "2026-11-07T11:58:00+03:00",
        "measurement_basis": "net_export",
        "source_version": "trade-desk-v1",
        "hours": [{"starts_at": "2026-11-08T09:00:00+03:00", "energy_mwh": "1.325"} | hour],
    }


@pytest.fixture
def intake(monkeypatch: pytest.MonkeyPatch) -> tuple[User, int, str]:
    system, plant = make_plant(monkeypatch)
    path = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/"
        f"{plant.pk}/production-plan/"
    )
    return system.member, system.tenant.pk, path


def signed_in(actor: User) -> Client:
    client = Client()
    client.force_login(actor)
    return client


def test_plan_retries_preserve_original_energy_and_can_fill_later_costs(
    intake: tuple[User, int, str],
) -> None:
    actor, _, path = intake
    client = signed_in(actor)

    def post(record: dict[str, Any]) -> dict[str, Any]:
        response = client.post(path, {"plans": [record]}, content_type="application/json")
        assert response.status_code == 200, response.content
        return cast(dict[str, Any], response.json())

    assert post(plan()) == {"plans_recorded": 1, "plans_unchanged": 0, "plans_enriched": 0}
    assert post(plan(**RATES)) == {"plans_recorded": 0, "plans_unchanged": 0, "plans_enriched": 1}
    for repeated in (plan(), plan(**RATES)):
        assert post(repeated) == {"plans_recorded": 0, "plans_unchanged": 1, "plans_enriched": 0}

    stored = PlantProductionPlanHour.objects.select_related("plan").get()
    assert stored.energy_mwh == Decimal("1.325")
    assert stored.starts_at.isoformat() == "2026-11-08T06:00:00+00:00"
    assert stored.plan.decision_at.isoformat() == "2026-11-07T08:58:00+00:00"
    assert stored.plan.recorded_by_id == actor.pk
    assert stored.plan.source_version == "trade-desk-v1"
    assert stored.surplus_cost_per_mwh == Decimal("-4.25")
    assert stored.cost_recorded_at is not None
    assert stored.cost_recorded_by_id == actor.pk

    changed = plan(**(RATES | {"shortfall_cost_per_mwh": "25"}))
    refusal = client.post(path, {"plans": [changed]}, content_type="application/json")
    assert refusal.status_code == 409, refusal.content
    assert refusal.json()["code"] == "production_plan_conflict"
    stored.refresh_from_db()
    assert stored.shortfall_cost_per_mwh == Decimal("18.12")


def test_conflicting_or_invalid_batch_preserves_all_existing_plans(
    intake: tuple[User, int, str],
) -> None:
    actor, _, path = intake
    client = signed_in(actor)
    existing = client.post(path, {"plans": [plan()]}, content_type="application/json")
    assert existing.status_code == 200, existing.content

    new_plan = plan(starts_at="2026-11-09T09:00:00+03:00") | {"target_date": "2026-11-09"}
    conflicting = plan(energy_mwh="2.5")
    refused = client.post(path, {"plans": [new_plan, conflicting]}, content_type="application/json")
    assert refused.status_code == 409, refused.content
    assert refused.json()["fields"]["plans.1.hours.0.energy_mwh"]
    assert PlantProductionPlan.objects.count() == 1

    intraday = plan() | {"decision_at": "2026-11-08T10:00:00+03:00"}
    refused = client.post(path, {"plans": [new_plan, intraday]}, content_type="application/json")
    assert refused.status_code == 400, refused.content
    assert refused.json()["fields"]["plans.1.decision_at"]
    assert PlantProductionPlan.objects.count() == 1


@pytest.mark.parametrize(
    ("body", "field"),
    [
        (plan(starts_at="2026-11-08T09:00:00"), "plans.0.hours.0.starts_at"),
        (plan(starts_at="2026-11-08T09:30:00+03:00"), "plans.0.hours.0.starts_at"),
        (plan(starts_at="2026-11-09T00:00:00+03:00"), "plans.0.hours.0.starts_at"),
        (plan(currency="TRY"), "plans.0.hours.0"),
        (plan(energy_mwh="NaN"), "plans.0.hours.0.energy_mwh"),
        (plan(**RATES) | {"measurement_basis": "ac_generation"}, "plans.0.measurement_basis"),
    ],
)
def test_invalid_calendar_values_rates_and_energy_are_rejected(
    intake: tuple[User, int, str], body: dict[str, Any], field: str
) -> None:
    actor, _, path = intake
    result = signed_in(actor).post(path, {"plans": [body]}, content_type="application/json")
    assert result.status_code == 400, result.content
    assert result.json()["fields"][field]
    assert not PlantProductionPlan.objects.exists()


def test_viewer_and_other_tenant_admin_cannot_import(intake: tuple[User, int, str]) -> None:
    _, tenant_id, path = intake
    viewer = User.objects.create_user(username="plan_viewer")
    Membership.objects.create(tenant_id=tenant_id, user=viewer, role=WorkspaceRole.VIEWER)
    other_admin = User.objects.create_user(username="other_plan_admin")
    other_tenant = Tenant.objects.create(name="Other company")
    Membership.objects.create(tenant=other_tenant, user=other_admin, role=WorkspaceRole.ADMIN)

    for account, code in (
        (viewer, "workspace_admin_required"),
        (other_admin, "membership_required"),
    ):
        response = signed_in(account).post(
            path, {"plans": [plan()]}, content_type="application/json"
        )
        assert (response.status_code, response.json()["code"]) == (403, code)
    assert not PlantProductionPlan.objects.exists()


def test_repeated_local_clock_hour_keeps_both_utc_intervals(intake: tuple[User, int, str]) -> None:
    actor, tenant_id, path = intake
    Region.objects.filter(tenant_id=tenant_id).update(timezone="Europe/Berlin")
    record = plan() | {
        "target_date": "2026-10-25",
        "decision_at": "2026-10-24T10:00:00+02:00",
        "hours": [
            {"starts_at": "2026-10-25T02:00:00+02:00", "energy_mwh": "1"},
            {"starts_at": "2026-10-25T02:00:00+01:00", "energy_mwh": "2"},
        ],
    }
    response = signed_in(actor).post(path, {"plans": [record]}, content_type="application/json")
    assert response.status_code == 200, response.content
    starts = PlantProductionPlanHour.objects.order_by("starts_at").values_list(
        "starts_at", flat=True
    )
    assert [start.isoformat() for start in starts] == [
        "2026-10-25T00:00:00+00:00",
        "2026-10-25T01:00:00+00:00",
    ]


def test_concurrent_imports_of_different_energy_accept_only_one_revision(
    intake: tuple[User, int, str],
) -> None:
    actor, _, path = intake
    barrier = Barrier(2)

    def submit(energy_mwh: str) -> tuple[int, str]:
        close_old_connections()
        try:
            client = signed_in(actor)
            barrier.wait(timeout=10)
            result = client.post(
                path, {"plans": [plan(energy_mwh=energy_mwh)]}, content_type="application/json"
            )
            return result.status_code, energy_mwh
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(submit, energy) for energy in ("1.5", "2.5")]
        outcomes = dict(future.result(timeout=20) for future in futures)
    assert outcomes.keys() == {200, 409}
    assert PlantProductionPlanHour.objects.get().energy_mwh == Decimal(outcomes[200])
