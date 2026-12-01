from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, cast

from pyracast.forecast_method.contract import Member
from pyracast.forecasts.faults import decoding, finite_numbers
from pyracast.plants.forecasting import (
    missing_forecast,
    stored_figure,
    stored_result,
    stored_scenario,
)
from pyracast.plants.incident_forecasts import MethodDayPower, incident_scenario
from pyracast.plants.issued_forecasts import MethodDay, issue_is_stale
from pyracast.plants.models import ForecastSeries, MethodIssue, Plant, PlantConfiguration
from pyracast.plants.numerics import PowerInterval
from pyracast.solar import daylight_window


@dataclass(frozen=True, slots=True)
class Issue:
    version: ForecastSeries
    slot_at: datetime
    issued_at: datetime
    members: tuple[Member, ...]


def method_result(
    issue: MethodIssue, series: ForecastSeries, resolution_minutes: int
) -> tuple[dict[str, Any], Issue]:
    with decoding("method_issue", issue.pk):
        return _issue_result(issue, series, str(resolution_minutes))


def _issue_result(
    issue: MethodIssue, series: ForecastSeries, resolution: str
) -> tuple[dict[str, Any], Issue]:
    payloads = cast(dict[str, object], issue.payloads)
    result = stored_result(payloads[resolution])
    finite_numbers(result)
    limit = stored_figure(result["limit_mw"])
    if limit is not None and limit <= 0:
        raise ValueError("Stored issue limit must be positive.")
    if stored_figure(result["factor"]) is None:
        raise TypeError("Stored issue factor must be a number.")
    if not isinstance(result["model_version"], str) or not isinstance(
        result["configuration"], dict
    ):
        raise TypeError("Stored issue has an invalid model version or configuration.")
    members = result["provenance"]["members"]
    if not isinstance(members, list) or not all(isinstance(name, str) for name in members):
        raise TypeError("Stored issue members are not an array of names.")
    return result, Issue(
        series, issue.slot_at, issue.issued_at, tuple(Member(name) for name in members)
    )


def method_outlook(
    plant: Plant,
    day: MethodDay,
    target_date: date,
    resolution_minutes: int,
    now: datetime,
    *,
    past: bool,
) -> dict[str, Any]:
    issue = day.issue
    if issue is None:
        return missing_forecast(plant, target_date, now) | {"selection": None, "issue": None}
    resolution = str(resolution_minutes)
    with decoding("method_issue", issue.pk):
        stored, public_issue = _issue_result(issue, day.series, resolution)
        scenario = _frozen_scenario(issue.outage_scenarios, resolution) if past else None
        steps = None if past else _issue_steps(issue.steps)
    result = deepcopy(stored)
    result["provenance"] = {
        "series": public_issue.version.value,
        "slot_at": public_issue.slot_at.isoformat(),
        "issued_at": public_issue.issued_at.isoformat(),
        "members": [member.value for member in public_issue.members],
    }
    configuration = cast(PlantConfiguration, issue.configuration)
    binding = configuration.binding
    if past:
        result["quality_flags"].append("archived_forecast")
    if configuration.pk != plant.current_configuration_id:
        result["quality_flags"].append("previous_configuration")
    stale = not past and issue_is_stale(issue, now)
    outlook = {
        "plant_id": plant.pk,
        "date": target_date.isoformat(),
        "timezone": binding.timezone,
        "as_of": (min(now, issue.cutoff_at) if past else now).astimezone(UTC).isoformat(),
        "configuration_id": configuration.pk,
        "snapshot_id": None,
        "issuance_id": None,
        "calibration_id": None,
        "source_kind": "forecast",
        "freshness": "archived" if past else "stale" if stale else "fresh",
        "stale_reason": "collection_overdue" if stale else None,
        "unavailable_reason": None,
        "result": result,
        "regional_irradiance": None,
        "selection": None,
        "issue": public_issue,
        "outage_scenario": scenario,
    }
    if steps is not None:
        daylight = daylight_window(
            target_date, binding.timezone, binding.latitude, binding.longitude
        )
        power = MethodDayPower(steps, daylight)
        outlook["outage_scenario"] = incident_scenario(
            outlook, target_date, resolution_minutes, now, method_day=power
        ).scenario
    return outlook


def _frozen_scenario(scenarios: Any, resolution: str) -> dict[str, Any] | None:
    scenario = scenarios[resolution]
    if scenario is not None:
        stored_scenario(scenario)
        finite_numbers(scenario)
    return deepcopy(cast(dict[str, Any] | None, scenario))


def _issue_steps(stored: object) -> tuple[PowerInterval, ...]:
    if not isinstance(stored, list) or not stored:
        raise TypeError("Stored issue steps are not a nonempty array.")
    steps: list[PowerInterval] = []
    for row in stored:
        start, end = _step_instant(row["start"]), _step_instant(row["end"])
        power = stored_figure(row["power_mw"])
        if power is None or power < 0:
            raise ValueError("Stored issue step power must be nonnegative.")
        if end <= start or (steps and start < steps[-1].end):
            raise ValueError("Stored issue steps must be ascending and non-overlapping.")
        steps.append(PowerInterval(start, end, power))
    return tuple(steps)


def _step_instant(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    if moment.utcoffset() is None:
        raise ValueError("Stored issue step has no UTC offset.")
    return moment.astimezone(UTC)
