from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, cast

from pyracast.forecasts.faults import decoding, finite_numbers
from pyracast.plants.forecasting import (
    _stored_figure,
    _stored_result,
    _stored_scenario,
    missing_forecast,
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
    members: tuple[str, ...]


def method_result(
    issue: MethodIssue, series: ForecastSeries, resolution_minutes: int
) -> tuple[dict[str, Any], Issue]:
    with decoding("method_issue", issue.pk):
        payloads = cast(dict[str, object], issue.payloads)
        result = _stored_result(payloads[str(resolution_minutes)])
        finite_numbers(result)
        members = result["provenance"]["members"]
        if not isinstance(members, list) or not all(isinstance(member, str) for member in members):
            raise TypeError("Stored issue members are not an array of names.")
    return result, Issue(series, issue.slot_at, issue.issued_at, tuple(members))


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
    stored, public_issue = method_result(issue, day.series, resolution_minutes)
    result = deepcopy(stored)
    result["provenance"] = {
        "series": public_issue.version.value,
        "slot_at": public_issue.slot_at.isoformat(),
        "issued_at": public_issue.issued_at.isoformat(),
        "members": list(public_issue.members),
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
    }
    if past:
        outlook["outage_scenario"] = _frozen_scenario(
            issue.pk, issue.outage_scenarios, resolution_minutes
        )
    else:
        daylight = daylight_window(
            target_date, binding.timezone, binding.latitude, binding.longitude
        )
        power = MethodDayPower(_issue_steps(issue.pk, issue.steps), daylight)
        outlook["outage_scenario"] = incident_scenario(
            outlook, target_date, resolution_minutes, now, method_day=power
        ).scenario
    return outlook


def _frozen_scenario(
    issue_id: int, scenarios: Any, resolution_minutes: int
) -> dict[str, Any] | None:
    with decoding("method_issue", issue_id):
        scenario = scenarios[str(resolution_minutes)]
        if scenario is not None:
            _stored_scenario(scenario)
            finite_numbers(scenario)
    return deepcopy(cast(dict[str, Any] | None, scenario))


def _issue_steps(issue_id: int, stored: object) -> tuple[PowerInterval, ...]:
    with decoding("method_issue", issue_id):
        if not isinstance(stored, list) or not stored:
            raise TypeError("Stored issue steps are not a nonempty array.")
        steps = tuple(
            PowerInterval(
                datetime.fromisoformat(row["start"]),
                datetime.fromisoformat(row["end"]),
                row["power_mw"],
            )
            for row in stored
        )
        for step in steps:
            _stored_figure(step.power_mw)
            if (
                step.power_mw is None
                or step.start.utcoffset() is None
                or step.end.utcoffset() is None
                or step.end <= step.start
            ):
                raise ValueError("Stored issue steps have invalid bounds or power.")
    return steps
