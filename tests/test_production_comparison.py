from datetime import date, timedelta

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

from pyracast.accounts.models import Membership, Tenant
from pyracast.plants.models import Plant
from pyracast.plants.performance import production_comparison
from pyracast.regions.models import Region
from tests.support.domain import NOW, System
from tests.support.plant_operations import make_plant
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)
FIRST = date(2026, 11, 3)


def _path(system: System, plant: Plant) -> str:
    return (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/performance/"
    )


def test_the_comparison_keeps_its_access_rules_and_date_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    client, path = Client(), _path(system, plant)
    day = (NOW.date() - timedelta(days=1)).isoformat()

    assert client.get(path).status_code == 401
    outsider = User.objects.create_user("outsider")
    Membership.objects.create(user=outsider, tenant=Tenant.objects.create(name="Other"))
    client.force_login(outsider)
    assert client.get(path).status_code == 403
    client.force_login(system.member)
    assert client.get(path).json()["requested_days"] == 30
    refused = client.get(
        path, {"start_date": (FIRST - timedelta(days=366)).isoformat(), "end_date": day}
    )
    assert refused.status_code == 400
    assert set(refused.json()["fields"]) == {"start_date"}
    for query in (
        {"start_date": "bad"},
        {"data_source": ""},
        {"data_source": ["unknown", "satellite"]},
        {"data_source": "estimated_actuals"},
        {"comparison": "archived_forecast"},
        {"issuance_cutoff": "06:00"},
        {"daylight_only": "true"},
        {"start_date": day},
    ):
        response = client.get(path, query)
        assert (response.status_code, response.json()["code"]) == (400, "invalid_request")
    Region.objects.filter(pk=plant.region_id).update(deleted_at=NOW)
    assert client.get(path).status_code == 404
    for first, last in (
        (FIRST, FIRST - timedelta(days=1)),
        (FIRST, FIRST + timedelta(days=90)),
        (NOW.date(), NOW.date()),
        (date(2020, 1, 1), date(2020, 1, 2)),
    ):
        with pytest.raises(ValidationError):
            production_comparison(plant, start_date=first, end_date=last)


@pytest.mark.parametrize("days", [10, 90])
def test_comparison_has_a_fixed_query_budget(series_reads: SeriesReads, days: int) -> None:
    read = series_reads
    read.publish(-days)
    for offset in range(-10, 0):
        read.meter(offset)
        read.issue(offset)
    with CaptureQueriesContext(connection) as queries:
        answer = production_comparison(
            read.plant, start_date=local_day(-days), end_date=local_day(-1)
        )
    assert len(queries) <= 8
    assert answer["requested_days"] == days
    assert answer["matched_days"] == 10


def test_comparison_includes_zero_measured_production(series_reads: SeriesReads) -> None:
    read = series_reads
    read.publish(-1)
    read.issue(-1)
    read.meter(-1, energy_mwh=0)
    answer = production_comparison(read.plant, start_date=local_day(-1), end_date=local_day(-1))
    [day] = answer["days"]
    assert day["status"] == "matched"
    assert day["measured_energy_mwh"] == 0
    assert day["error_mwh"] == day["predicted_energy_mwh"]
    assert answer["relative_error"] is None
