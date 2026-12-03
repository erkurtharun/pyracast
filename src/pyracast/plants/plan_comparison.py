from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from math import fsum, isfinite
from typing import TYPE_CHECKING, Literal, TypedDict

from django.contrib.postgres.expressions import ArraySubquery
from django.db.models import F, OuterRef, Q, Subquery

from pyracast.forecasts.faults import CALCULATION_FAULTS, log_fault
from pyracast.irradiance import local_day_bounds
from pyracast.plants.compared_hours import compared_hours, finite_mean
from pyracast.plants.issued_forecasts import comparison_issues_by_id
from pyracast.plants.method_outlook import past_method_issue, retrospective_value
from pyracast.plants.models import (
    ForecastSeries,
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantProductionPlan,
    PlantProductionPlanHour,
)
from pyracast.plants.plan_financial_scenario import (
    PlanFinancialScenario,
    PlanScenarioHour,
    plan_financial_scenario,
    scenario_hour_cost,
)
from pyracast.plants.plan_replay import verified_plan_replays

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations

    from pyracast.plants.production import NativeProduction, NativeProductionDay

type PlanMode = Literal["live", "historical"]
PLAN_MODES = ("live", "historical")
HOUR = timedelta(hours=1)


class _IssueIds(TypedDict):
    live_issue_id: int | None
    historical_issue_ids: list[int]
    current_measurement_basis: str | None


class PlanComparisonHour(TypedDict):
    start: datetime
    end: datetime
    planned_energy_mwh: float
    forecast_energy_mwh: float | None
    actual_energy_mwh: float | None
    provisional_production: bool
    plan_cost: Decimal | None
    pyracast_cost: Decimal | None
    savings: Decimal | None
    currency: str | None


class PlanComparisonDay(TypedDict):
    source: str
    source_version: str
    measurement_basis: str
    measurement_basis_matches: bool
    decision_at: datetime
    forecast_slot_at: datetime | None
    forecast_issued_at: datetime | None
    forecast_calculated_at: datetime | None
    forecast_configuration_assumed: bool | None
    planned_hours: int
    matched_hours: int
    planned_energy_mwh: float | None
    matched_actual_energy_mwh: float | None
    matched_planned_energy_mwh: float | None
    matched_forecast_energy_mwh: float | None
    hours: tuple[PlanComparisonHour, ...]


class _PlanErrors(TypedDict):
    plan_absolute_error_mwh: float | None
    forecast_absolute_error_mwh: float | None
    absolute_error_reduction_mwh: float | None
    plan_hourly_mae_mwh: float | None
    forecast_hourly_mae_mwh: float | None


class PlanComparisonSummary(_PlanErrors):
    mode: PlanMode
    live_forecast_days: int
    historical_forecast_days: int
    historical_assumed_days: int
    incompatible_plan_days: int
    matched_hours: int
    planned_hours: int
    provisional_hours: int
    financial_scenario: PlanFinancialScenario


@dataclass(frozen=True, slots=True)
class _PlanHour:
    start: datetime
    end: datetime
    planned: Decimal
    forecast: float | None
    actual: float | None
    provisional: bool
    shortfall_cost: Decimal | None
    surplus_cost: Decimal | None
    currency: str | None

    def scenario_hour(self) -> PlanScenarioHour | None:
        if self.actual is None or self.forecast is None:
            return None
        return PlanScenarioHour(
            actual_mwh=Decimal(str(self.actual)),
            plan_mwh=self.planned,
            forecast_mwh=Decimal(str(self.forecast)),
            shortfall_cost_per_mwh=self.shortfall_cost,
            surplus_cost_per_mwh=self.surplus_cost,
            currency=self.currency,
        )

    def report(self, *, priced_basis: bool) -> PlanComparisonHour:
        scenario_hour = self.scenario_hour() if priced_basis else None
        costs = scenario_hour_cost(scenario_hour) if scenario_hour is not None else None
        plan_cost, pyracast_cost, savings = costs or (None, None, None)
        return {
            "start": self.start,
            "end": self.end,
            "planned_energy_mwh": float(self.planned),
            "forecast_energy_mwh": self.forecast,
            "actual_energy_mwh": self.actual,
            "provisional_production": self.provisional,
            "plan_cost": plan_cost,
            "pyracast_cost": pyracast_cost,
            "savings": savings,
            "currency": self.currency if costs else None,
        }


def _plans(
    plant: Plant, first: date, last: date, now: datetime
) -> tuple[WithAnnotations[PlantProductionPlan, _IssueIds], ...]:
    candidates = MethodIssue.objects.filter(
        plant_id=OuterRef("plant_id"),
        target_date=OuterRef("target_date"),
        configuration__measurement_basis=OuterRef("measurement_basis"),
        status=MethodIssueStatus.ISSUED,
        version=ForecastSeries.OPEN_BLEND_V2,
        mode="paid",
        issued_at__lte=now,
    )
    live = candidates.filter(
        origin=MethodIssueOrigin.LIVE,
        issued_at__lte=OuterRef("decision_at"),
        issued_at__lt=F("cutoff_at"),
    ).order_by("-issued_at", "-slot_at", "-pk")
    historical = candidates.filter(
        Q(diagnostics__contains={"configuration_assumed": True})
        | Q(diagnostics__contains={"configuration_assumed": False}),
        origin=MethodIssueOrigin.RETROSPECTIVE,
        slot_at__lte=OuterRef("decision_at"),
        inputs__has_key="target_runs",
    ).order_by("-slot_at", "-issued_at", "-pk")
    rows = (
        PlantProductionPlan.objects.filter(
            plant=plant,
            target_date__range=(first, last),
            decision_at__lte=now,
            recorded_at__lte=now,
        )
        .order_by("target_date", "-decision_at", "-pk")
        .distinct("target_date")
        .annotate(
            live_issue_id=Subquery(live.values("pk")[:1]),
            historical_issue_ids=ArraySubquery(historical.values("pk")),
            current_measurement_basis=F("plant__current_configuration__measurement_basis"),
        )
    )
    return tuple(rows)


def _forecast_by_interval(issue: MethodIssue | None) -> dict[tuple[datetime, datetime], float]:
    if issue is None:
        return {}
    try:
        if issue.origin == MethodIssueOrigin.RETROSPECTIVE:
            result = retrospective_value(issue, 60)
        else:
            result, _, _ = past_method_issue(issue, 60)
        figures = {}
        seen = set()
        for interval in result["intervals"]:
            key = (
                datetime.fromisoformat(interval["start"]).astimezone(UTC),
                datetime.fromisoformat(interval["end"]).astimezone(UTC),
            )
            if key in seen:
                raise ValueError("A forecast hour occurs more than once.")
            seen.add(key)
            value = interval.get("energy_mwh")
            if value is not None and value >= 0 and isfinite(value):
                figures[key] = float(value)
    except CALCULATION_FAULTS as error:
        log_fault("plant", issue.plant_id, issue.target_date, "plan_comparison", error)
        return {}
    return figures


def _hours(
    rows: Sequence[PlantProductionPlanHour],
    production: NativeProductionDay,
    forecast: dict[tuple[datetime, datetime], float],
    *,
    basis_matches: bool,
) -> tuple[_PlanHour, ...]:
    by_start = {row.starts_at.astimezone(UTC): row for row in rows}
    starts = [{"start": start.isoformat(), "end": (start + HOUR).isoformat()} for start in by_start]
    return tuple(
        _PlanHour(
            start=hour.start,
            end=hour.end,
            planned=by_start[hour.start].energy_mwh,
            forecast=forecast.get((hour.start, hour.end)),
            actual=hour.measured_energy_mwh if basis_matches else None,
            provisional=basis_matches and hour.provisional_production,
            shortfall_cost=by_start[hour.start].shortfall_cost_per_mwh,
            surplus_cost=by_start[hour.start].surplus_cost_per_mwh,
            currency=by_start[hour.start].currency,
        )
        for hour in compared_hours(starts, production, daylight_only=False)
    )


def _sum(values: Iterable[float]) -> float | None:
    try:
        return fsum(values)
    except OverflowError:
        return None


def _day_report(
    plan: PlantProductionPlan,
    issue: MethodIssue | None,
    hours: tuple[_PlanHour, ...],
    matched: list[PlanScenarioHour],
    timezone: str,
    *,
    basis_matches: bool,
    configuration_assumed: bool | None,
) -> PlanComparisonDay:
    start, end = local_day_bounds(plan.target_date, timezone)
    complete = len(hours) * HOUR == end - start and all(
        hour.start == start + index * HOUR for index, hour in enumerate(hours)
    )
    live = issue is not None and issue.origin == MethodIssueOrigin.LIVE
    return {
        "source": plan.source,
        "source_version": plan.source_version,
        "measurement_basis": plan.measurement_basis,
        "measurement_basis_matches": basis_matches,
        "decision_at": plan.decision_at,
        "forecast_slot_at": issue.slot_at if issue else None,
        "forecast_issued_at": issue.issued_at if issue and live else None,
        "forecast_calculated_at": issue.issued_at if issue and not live else None,
        "forecast_configuration_assumed": configuration_assumed,
        "planned_hours": len(hours),
        "matched_hours": len(matched),
        "planned_energy_mwh": _sum(float(hour.planned) for hour in hours) if complete else None,
        "matched_actual_energy_mwh": _sum(float(hour.actual_mwh) for hour in matched)
        if matched
        else None,
        "matched_planned_energy_mwh": _sum(float(hour.plan_mwh) for hour in matched)
        if matched
        else None,
        "matched_forecast_energy_mwh": _sum(float(hour.forecast_mwh) for hour in matched)
        if matched
        else None,
        "hours": tuple(
            hour.report(priced_basis=plan.measurement_basis == MeasurementBasis.NET_EXPORT)
            for hour in hours
        ),
    }


def _errors(hours: Iterable[PlanScenarioHour]) -> _PlanErrors:
    paired = [
        (
            abs(float(hour.plan_mwh) - float(hour.actual_mwh)),
            abs(float(hour.forecast_mwh) - float(hour.actual_mwh)),
        )
        for hour in hours
    ]
    return {
        "plan_absolute_error_mwh": _sum(plan for plan, _ in paired) if paired else None,
        "forecast_absolute_error_mwh": _sum(forecast for _, forecast in paired) if paired else None,
        "absolute_error_reduction_mwh": _sum(plan - forecast for plan, forecast in paired)
        if paired
        else None,
        "plan_hourly_mae_mwh": finite_mean([plan for plan, _ in paired]),
        "forecast_hourly_mae_mwh": finite_mean([forecast for _, forecast in paired]),
    }


def plan_comparison(
    plant: Plant, production: NativeProduction, now: datetime, mode: PlanMode
) -> tuple[PlanComparisonSummary, dict[date, PlanComparisonDay]]:
    plans = _plans(plant, production.days[0].date, production.days[-1].date, now)
    verified = verified_plan_replays(
        plant.pk, {pk for plan in plans for pk in plan.historical_issue_ids}
    )
    historical = {
        plan.pk: pk
        for plan in plans
        if (pk := next((pk for pk in plan.historical_issue_ids if pk in verified), None))
        is not None
    }
    selected_ids = (
        {plan.pk: plan.live_issue_id for plan in plans}
        if mode == "live"
        else {plan.pk: historical.get(plan.pk) for plan in plans}
    )
    issues = comparison_issues_by_id(
        plant.pk, {pk for pk in selected_ids.values() if pk is not None}
    )
    rows: defaultdict[int, list[PlantProductionPlanHour]] = defaultdict(list)
    for row in PlantProductionPlanHour.objects.filter(plan_id__in=selected_ids).order_by(
        "starts_at"
    ):
        rows[row.plan_id].append(row)
    production_by_day = {day.date: day for day in production.days}
    reports = {}
    all_matched = []
    provisional_hours = 0
    priced_basis = True
    for plan in plans:
        issue_id = selected_ids[plan.pk]
        issue = issues.get(issue_id) if issue_id is not None else None
        day = production_by_day[plan.target_date]
        basis_matches = plan.measurement_basis == plan.current_measurement_basis
        hours = _hours(
            rows[plan.pk], day, _forecast_by_interval(issue), basis_matches=basis_matches
        )
        paired = [(hour, match) for hour in hours if (match := hour.scenario_hour()) is not None]
        matched = [match for _, match in paired]
        all_matched.extend(matched)
        if matched:
            priced_basis &= plan.measurement_basis == MeasurementBasis.NET_EXPORT
        provisional_hours += sum(hour.provisional for hour, _ in paired)
        assumed = verified.get(issue_id, False) if issue_id is not None else None
        reports[day.date] = _day_report(
            plan,
            issue,
            hours,
            matched,
            production.timezone,
            basis_matches=basis_matches,
            configuration_assumed=assumed,
        )
    return (
        {
            "mode": mode,
            "live_forecast_days": sum(plan.live_issue_id is not None for plan in plans),
            "historical_forecast_days": len(historical),
            "historical_assumed_days": sum(verified[pk] for pk in historical.values()),
            "incompatible_plan_days": sum(
                not report["measurement_basis_matches"] for report in reports.values()
            ),
            "matched_hours": len(all_matched),
            "planned_hours": sum(report["planned_hours"] for report in reports.values()),
            "provisional_hours": provisional_hours,
            **_errors(all_matched),
            "financial_scenario": plan_financial_scenario(
                all_matched, supported_basis=priced_basis
            ),
        },
        reports,
    )
