from collections.abc import Mapping
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils.dateparse import parse_datetime

from pyracast.accounts.models import Membership, Tenant
from pyracast.forecast_method.contract import Member
from pyracast.irradiance import local_day_bounds
from pyracast.plants.models import (
    MeasurementBasis,
    PlantProductionPlan,
    PlantProductionPlanHour,
    ProductionObservation,
    ProductionPlanSource,
)
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.series_reads import HOUR, SeriesReads, local_day, retrospective_plan_issue
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


def _start(read: SeriesReads, offset: int) -> datetime:
    return local_day_bounds(local_day(offset), read.system.binding.timezone)[0]


def _plan(
    read: SeriesReads,
    offset: int,
    energy: Mapping[int, int],
    *,
    priced: bool = False,
) -> PlantProductionPlan:
    start = _start(read, offset)
    plan = PlantProductionPlan.objects.create(
        plant=read.plant,
        target_date=local_day(offset),
        decision_at=start - 12 * HOUR,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        source=ProductionPlanSource.COMPANY,
        source_version="dispatch-sheet-1",
        recorded_by=read.system.member,
    )
    PlantProductionPlanHour.objects.bulk_create(
        PlantProductionPlanHour(
            plan=plan,
            starts_at=start + hour * HOUR,
            energy_mwh=Decimal(value),
            shortfall_cost_per_mwh=Decimal(10) if priced else None,
            surplus_cost_per_mwh=Decimal(4) if priced else None,
            currency="TRY" if priced else None,
            cost_recorded_at=NOW if priced else None,
            cost_recorded_by=read.system.member if priced else None,
        )
        for hour, value in energy.items()
    )
    return plan


def _comparison(read: SeriesReads, mode: str = "live") -> tuple[dict[str, Any], dict[str, Any]]:
    data = read.read("performance", plan_mode=mode)
    [day] = data["days"]
    return data["plan_comparison"], day


def test_plan_compares_both_errors_and_costs_on_identical_hours_with_earlier_live_issue(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    plan = _plan(read, -1, {12: 18, 13: 2, 14: 0}, priced=True)
    early = read.issue(-1, issued_at=plan.decision_at, power_mw=10)
    later = read.issue(-1, issued_at=plan.decision_at + timedelta(minutes=1), power_mw=20)
    read.meter(-1, energy_mwh=8)
    ProductionObservation.objects.filter(
        plant=read.plant, starts_at=_start(read, -1) + 14 * HOUR
    ).delete()

    summary, day = _comparison(read)
    report = day["plan_comparison"]
    assert parse_datetime(day["issue"]["issued_at"]) == later.issued_at
    assert parse_datetime(report["decision_at"]) == plan.decision_at
    assert parse_datetime(report["forecast_issued_at"]) == early.issued_at
    assert report["forecast_calculated_at"] is None
    assert report["planned_energy_mwh"] is None
    assert (report["matched_actual_energy_mwh"], report["matched_planned_energy_mwh"]) == (16, 20)
    assert report["matched_forecast_energy_mwh"] == 20
    hours = report["hours"]
    assert [row["planned_energy_mwh"] for row in hours] == [18, 2, 0]
    assert [row["forecast_energy_mwh"] for row in hours] == [10, 10, 10]
    assert [row["actual_energy_mwh"] for row in hours] == [8, 8, None]
    assert [Decimal(row["savings"]) if row["savings"] else None for row in hours] == [80, 4, None]
    assert (summary["matched_hours"], summary["planned_hours"]) == (2, 3)
    assert (summary["plan_absolute_error_mwh"], summary["forecast_absolute_error_mwh"]) == (16, 4)
    assert (summary["plan_hourly_mae_mwh"], summary["forecast_hourly_mae_mwh"]) == (8, 2)
    assert summary["absolute_error_reduction_mwh"] == 12
    scenario = summary["financial_scenario"]
    assert (scenario["status"], scenario["currency"], scenario["priced_hours"]) == (
        "available",
        "TRY",
        2,
    )
    assert (Decimal(scenario["plan_cost"]), Decimal(scenario["pyracast_cost"])) == (
        Decimal(124),
        Decimal(40),
    )
    assert Decimal(scenario["savings"]) == 84


@pytest.mark.parametrize("assumed", [False, True])
def test_historical_mode_uses_only_retrospective_reference_before_company_decision(
    series_reads: SeriesReads, assumed: bool
) -> None:
    read = series_reads
    plan = _plan(read, -1, dict.fromkeys(range(24), 1))
    old = retrospective_plan_issue(read, -1, time(8, 0), power_mw=3, assumed=assumed)
    retrospective_plan_issue(read, -1, time(14, 0), power_mw=5)
    read.meter(-1, energy_mwh=0)

    live, live_day = _comparison(read)
    assert live_day["predicted_energy_mwh"] is not None
    assert live["matched_hours"] == 0
    assert live["absolute_error_reduction_mwh"] is None
    assert live["financial_scenario"]["reason"] == "no_matched_hours"
    assert live_day["plan_comparison"]["planned_energy_mwh"] == 24
    historical, historical_day = _comparison(read, "historical")
    assert (historical["mode"], historical["historical_forecast_days"]) == ("historical", 1)
    assert historical["historical_assumed_days"] == int(assumed)
    assert historical["live_forecast_days"] == 0
    assert historical["matched_hours"] == 24
    assert historical["financial_scenario"]["reason"] == "missing_costs"
    assert historical_day["predicted_energy_mwh"] == live_day["predicted_energy_mwh"]
    report = historical_day["plan_comparison"]
    assert parse_datetime(report["decision_at"]) == plan.decision_at
    assert parse_datetime(report["forecast_slot_at"]) == old.slot_at
    assert parse_datetime(report["forecast_calculated_at"]) == old.issued_at
    assert report["forecast_configuration_assumed"] is assumed
    assert report["forecast_issued_at"] is None


@pytest.mark.parametrize("defect", ["future_cycle", "wrong_hash", "missing_manifest"])
def test_replay_requires_retained_weather_with_a_cycle_before_the_decision(
    series_reads: SeriesReads, defect: str
) -> None:
    read = series_reads
    _plan(read, -1, {12: 10})
    read.meter(-1, energy_mwh=8)
    if defect == "missing_manifest":
        read.retrospective(-1, time(8, 0), power_mw=3)
    else:
        issue = retrospective_plan_issue(read, -1, time(8, 0), power_mw=3)
        run = issue.inputs["target_runs"][Member.ICON_GLOBAL.value]
        if defect == "future_cycle":
            run["initialised_at"] = (issue.slot_at + timedelta(days=1)).isoformat()
        else:
            run["sha256"] = "e" * 64
        stored_again(issue)

    summary, day = _comparison(read, "historical")
    assert day["predicted_energy_mwh"] is not None
    assert day["plan_comparison"]["forecast_configuration_assumed"] is None
    assert summary["historical_forecast_days"] == summary["matched_hours"] == 0


def test_a_malformed_newest_replay_falls_back_to_auditable_older_weather(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _plan(read, -1, {12: 10})
    read.meter(-1, energy_mwh=8)
    older = retrospective_plan_issue(read, -1, time(8, 0), power_mw=3, assumed=False)
    newer = retrospective_plan_issue(read, -1, time(9, 0), power_mw=4, assumed=True)
    stored_again(newer, inputs={**newer.inputs, "target_runs": None})

    summary, day = _comparison(read, "historical")
    assert summary["historical_forecast_days"] == summary["matched_hours"] == 1
    assert summary["historical_assumed_days"] == 0
    report = day["plan_comparison"]
    assert parse_datetime(report["forecast_slot_at"]) == older.slot_at
    assert report["forecast_configuration_assumed"] is False


def test_a_plan_remains_visible_without_any_eligible_forecast_or_meter_but_is_tenant_scoped(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _plan(read, -1, {12: 0})
    summary, day = _comparison(read)
    assert (summary["planned_hours"], summary["matched_hours"]) == (1, 0)
    assert summary["plan_absolute_error_mwh"] is None
    report = day["plan_comparison"]
    [hour] = report["hours"]
    assert hour["planned_energy_mwh"] == 0
    assert hour["forecast_energy_mwh"] is hour["actual_energy_mwh"] is None
    outsider = User.objects.create_user("plan-outsider")
    tenant = Tenant.objects.create(name="Other plan workspace")
    Membership.objects.create(tenant=tenant, user=outsider)
    client = Client()
    client.force_login(outsider)
    assert client.get(read.path("performance"), {"plan_mode": "historical"}).status_code == 403


@pytest.mark.parametrize("duplicate", [False, True])
def test_incomplete_or_duplicate_forecast_hours_cannot_score(
    series_reads: SeriesReads, duplicate: bool
) -> None:
    read = series_reads
    plan = _plan(read, -1, {12: 3, 13: 4})
    read.issue(
        -1,
        issued_at=plan.decision_at,
        power_mw=5,
        repeated_hour=12 if duplicate else None,
        missing_hour_energy=None if duplicate else 12,
    )
    read.meter(-1, energy_mwh=3)

    summary, day = _comparison(read)
    assert summary["matched_hours"] == (0 if duplicate else 1)
    missing, intact = day["plan_comparison"]["hours"]
    assert missing["forecast_energy_mwh"] is None
    assert missing["actual_energy_mwh"] == missing["planned_energy_mwh"] == 3
    assert intact["forecast_energy_mwh"] == (None if duplicate else 5)


def test_two_large_actuals_keep_plan_mae_finite_when_absolute_totals_overflow(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    plan = _plan(read, -1, {12: 4, 13: 4}, priced=True)
    read.issue(-1, issued_at=plan.decision_at, power_mw=7)
    read.meter(-1, energy_mwh=0, by_hour={12: 1e308, 13: 1e308})

    summary, day = _comparison(read)
    assert summary["matched_hours"] == 2
    assert summary["plan_hourly_mae_mwh"] == summary["forecast_hourly_mae_mwh"] == 1e308
    assert summary["plan_absolute_error_mwh"] is None
    assert summary["forecast_absolute_error_mwh"] is None
    assert day["plan_comparison"]["matched_actual_energy_mwh"] is None
    assert summary["financial_scenario"]["reason"] == "out_of_range"
    assert summary["financial_scenario"]["savings"] is None


def test_hourly_forecast_beyond_a_float_does_not_hide_the_company_plan(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    plan = _plan(read, -1, {12: 0})
    issue = read.issue(-1, issued_at=plan.decision_at)
    assert issue.payloads is not None
    issue.payloads["60"]["intervals"][12]["energy_mwh"] = 10**310
    stored_again(issue)

    summary, day = _comparison(read)
    assert summary["matched_hours"] == 0
    [hour] = day["plan_comparison"]["hours"]
    assert hour["forecast_energy_mwh"] is None
    assert hour["planned_energy_mwh"] == 0


def test_mismatched_basis_preserves_the_imported_company_values_and_suppresses_meter_data(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    plan = _plan(read, -1, {12: 12})
    start = _start(read, -1)
    read.issue(-1, issued_at=plan.decision_at)
    read.meter(-1, energy_mwh=5)
    response = read.client.post(
        read.path("production-plan"),
        {
            "plans": [
                {
                    "target_date": local_day(-1).isoformat(),
                    "decision_at": (plan.decision_at + timedelta(minutes=1)).isoformat(),
                    "measurement_basis": "ac_generation",
                    "source_version": "later-plan",
                    "hours": [{"starts_at": (start + 12 * HOUR).isoformat(), "energy_mwh": "35"}],
                }
            ]
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.json()

    summary, day = _comparison(read)
    assert summary["incompatible_plan_days"] == summary["planned_hours"] == 1
    assert day["measured_energy_mwh"] == 120
    report = day["plan_comparison"]
    assert report["measurement_basis"] == "ac_generation"
    assert report["measurement_basis_matches"] is False
    assert report["source_version"] == "later-plan"
    [hour] = report["hours"]
    assert hour["planned_energy_mwh"] == 35
    assert hour["actual_energy_mwh"] is None
    assert summary["matched_hours"] == 0


def test_parts_whose_actual_sum_overflows_leave_the_other_hours_scoreable(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    plan = _plan(read, -1, {12: 0, 13: 0}, priced=True)
    read.issue(-1, issued_at=plan.decision_at, power_mw=0)
    read.meter(-1, energy_mwh=0)
    configuration = read.plant.current_configuration
    assert configuration is not None
    start = _start(read, -1) + 12 * HOUR
    half_hour = timedelta(minutes=30)
    ProductionObservation.objects.filter(plant=read.plant, starts_at=start).delete()
    for begin in (start, start + half_hour):
        ProductionObservation.objects.create(
            plant=read.plant,
            configuration=configuration,
            starts_at=begin,
            ends_at=begin + half_hour,
            energy_mwh=1e308,
            recorded_by=read.system.member,
            source="meter",
        )

    summary, day = _comparison(read)
    assert summary["matched_hours"] == 1
    assert summary["financial_scenario"]["savings"] == "0"
    missing, intact = day["plan_comparison"]["hours"]
    assert missing["actual_energy_mwh"] is None
    assert intact["actual_energy_mwh"] == 0
    assert intact["plan_cost"] == intact["pyracast_cost"] == "0"
