from datetime import date, timedelta
from math import isfinite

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
    statements = [query["sql"] for query in queries]
    assert not any("plants_publishedseries" in sql for sql in statements)
    assert sum('FROM "plants_methodissue"' in sql for sql in statements) == 2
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


def test_daily_accuracy_uses_only_matched_days_with_signed_errors(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.publish(-3)
    read.issue(-3, power_mw=4)
    read.issue(-1, power_mw=4)
    for offset, energy in ((-3, 10), (-2, 1000), (-1, 100)):
        read.meter(offset, energy_mwh=0, by_hour={12: energy})

    answer = read.read(
        "performance", start_date=local_day(-3).isoformat(), end_date=local_day(-1).isoformat()
    )

    first, unmatched, last = answer["days"]
    assert unmatched["reason"] == "forecast_not_available"
    assert first["error_mwh"] > 0 > last["error_mwh"]
    assert first["measured_energy_mwh"] < last["measured_energy_mwh"]
    assert answer["matched_days"] == 2
    assert answer["daily_mae_mwh"] == pytest.approx((first["error_mwh"] - last["error_mwh"]) / 2)
    assert answer["daily_bias_mwh"] == pytest.approx((first["error_mwh"] + last["error_mwh"]) / 2)
    assert answer["relative_error"] == pytest.approx(
        (first["error_mwh"] - last["error_mwh"])
        / (first["measured_energy_mwh"] + last["measured_energy_mwh"])
    )


def test_daily_accuracy_stays_finite_for_two_large_measured_days(series_reads: SeriesReads) -> None:
    read = series_reads
    read.publish(-2)
    for offset in (-2, -1):
        read.issue(offset, power_mw=4)
        read.meter(offset, energy_mwh=0, by_hour={12: 1e308})
    read.client.raise_request_exception = False

    response = read.client.get(
        read.path("performance"),
        {"start_date": local_day(-2).isoformat(), "end_date": local_day(-1).isoformat()},
    )

    assert response.status_code == 200, response.content[:200]
    answer = response.json()
    assert answer["matched_days"] == 2
    assert [day["measured_energy_mwh"] for day in answer["days"]] == [1e308, 1e308]
    for key, expected in (
        ("daily_mae_mwh", 1e308),
        ("daily_bias_mwh", -1e308),
        ("relative_error", 1),
    ):
        assert isfinite(answer[key])
        assert answer[key] == pytest.approx(expected)
