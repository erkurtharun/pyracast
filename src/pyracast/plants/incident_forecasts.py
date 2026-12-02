from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Any, cast
from zoneinfo import ZoneInfo

from pyracast.forecasts.models import ForecastSnapshot
from pyracast.forecasts.sources import snapshot_rows
from pyracast.incidents.evidence import IncidentEvidence, select_incidents
from pyracast.irradiance import local_day_bounds
from pyracast.plants.forecast_sources import replay_composition
from pyracast.plants.forecasting import (
    forecast_daylight,
    power_intervals,
    power_limit,
)
from pyracast.plants.incident_policy import exclusions_changed
from pyracast.plants.models import CalibrationRun, PlantConfiguration
from pyracast.plants.numerics import PowerInterval, forecast
from pyracast.plants.operating_limits import OperatingLimit, affected_power
from pyracast.solar import Daylight, TimeWindows

SCENARIO_POLICY = "reported-operating-limits-v2"
EVIDENCE_CHANGED_FLAG = "calibration_evidence_changed"
CAPACITY_FIELDS = ("dc_capacity_mw", "inverter_capacity_mw", "export_limit_mw", "measurement_basis")


@dataclass(frozen=True)
class ScenarioResult:
    scenario: dict[str, object] | None
    evidence_changed: bool


@dataclass(frozen=True)
class MethodDayPower:
    steps: tuple[PowerInterval, ...]
    daylight: Daylight


def with_calibration_evidence(result: dict[str, object], changed: bool) -> dict[str, object]:
    flags = cast(list[str], result["quality_flags"])
    if changed == (EVIDENCE_CHANGED_FLAG in flags):
        return result
    updated = (
        [*flags, EVIDENCE_CHANGED_FLAG]
        if changed
        else [flag for flag in flags if flag != EVIDENCE_CHANGED_FLAG]
    )
    return {**result, "quality_flags": updated}


def declared_capacity_holds(
    incidents: Iterable[IncidentEvidence], configuration: PlantConfiguration
) -> dict[int, bool]:
    """Per revision id: whether the reported capacities still apply to `configuration`, that is
    the outage was declared under a configuration with the same capacities and meter basis."""
    rows = tuple(incidents)
    declared = PlantConfiguration.objects.filter(plant_id=configuration.plant_id).in_bulk(
        {row.declared_configuration_id for row in rows} - {configuration.pk}
    )
    declared[configuration.pk] = configuration
    return {
        row.revision_id: row.declared_configuration_id in declared
        and all(
            getattr(declared[row.declared_configuration_id], field) == getattr(configuration, field)
            for field in CAPACITY_FIELDS
        )
        for row in rows
    }


def operating_limits(
    incidents: Iterable[IncidentEvidence], holds: Mapping[int, bool]
) -> tuple[OperatingLimit, ...]:
    return tuple(
        OperatingLimit(
            row.starts_at,
            row.ends_at,
            row.available_dc_mw if holds[row.revision_id] else None,
            row.available_inverter_mw if holds[row.revision_id] else None,
            row.available_export_mw if holds[row.revision_id] else None,
        )
        for row in incidents
    )


def _limited_forecast(
    normal: dict[str, Any],
    configuration: PlantConfiguration,
    intervals: tuple[PowerInterval, ...],
    limits: tuple[OperatingLimit, ...],
    bounds: tuple[datetime, datetime],
    resolution_minutes: int,
    daylight: Daylight,
    *,
    energy_windows: TimeWindows | None = None,
    composed: bool = False,
    method: bool = False,
) -> dict[str, Any]:
    result: dict[str, Any] = forecast(
        affected_power(
            intervals,
            limits,
            dc_capacity_mw=configuration.dc_capacity_mw,
            normal_limit_mw=normal["limit_mw"] if method else power_limit(configuration),
            factor=1.0 if method else normal["factor"],
            net_export=method or configuration.measurement_basis == "net_export",
        ),
        start=bounds[0],
        end=bounds[1],
        resolution_minutes=resolution_minutes,
        limit_mw=None,
        daylight=daylight,
        energy_windows=energy_windows,
    )
    result.update(
        (key, normal[key])
        for key in ("factor", "limit_mw", "model_version", "configuration")
        if key in normal
    )
    if method:
        result["quality_flags"].remove("unvalidated_plant_proxy")
    if composed:
        source_ids = {row["start"]: row["source_snapshot_ids"] for row in normal["intervals"]}
        for row in result["intervals"]:
            row["source_snapshot_ids"] = source_ids[row["start"]]
        source_kinds = {row["start"]: row.get("source_kinds") for row in normal["intervals"]}
        for row in result["intervals"]:
            if source_kinds[row["start"]] is not None:
                row["source_kinds"] = source_kinds[row["start"]]
    return result


def _method_limits(
    incidents: tuple[IncidentEvidence, ...],
    configuration: PlantConfiguration,
) -> tuple[OperatingLimit, ...]:
    declared = PlantConfiguration.objects.filter(plant_id=configuration.plant_id).in_bulk(
        {row.declared_configuration_id for row in incidents if row.available_dc_mw is not None}
    )
    return tuple(
        OperatingLimit(
            row.starts_at,
            row.ends_at,
            None
            if row.available_dc_mw is None
            else (
                row.available_dc_mw
                * configuration.dc_capacity_mw
                / declared[row.declared_configuration_id].dc_capacity_mw
            ),
            row.available_inverter_mw,
            row.available_export_mw,
        )
        for row in incidents
    )


def incident_scenario(
    outlook: Mapping[str, Any],
    target_date: date,
    resolution_minutes: int,
    known_at: datetime,
    *,
    evidence_changed: bool | None = None,
    method_day: MethodDayPower | None = None,
) -> ScenarioResult:
    normal: dict[str, Any] | None = outlook.get("result")
    if normal is None:
        return ScenarioResult(None, False)
    configurations = PlantConfiguration.objects.filter(
        pk=outlook["configuration_id"], plant_id=outlook["plant_id"]
    )
    if method_day is None:
        configuration = configurations.select_related("binding").get()
        start, end = local_day_bounds(target_date, configuration.binding.timezone)
        if evidence_changed is None and outlook["calibration_id"] is not None:
            calibration = CalibrationRun.objects.select_related("binding").get(
                pk=outlook["calibration_id"], configuration=configuration
            )
            evidence_changed = exclusions_changed(calibration, known_at)
    else:
        configuration = configurations.get()
        start, end = method_day.steps[0].start, method_day.steps[-1].end
    evidence_changed = bool(evidence_changed)
    incidents = select_incidents(configuration.plant_id, start, end, known_at)
    scenario_needed = bool(incidents) and (
        known_at >= end
        or any(
            row.starts_at <= known_at and (row.ends_at is None or row.ends_at > known_at)
            for row in incidents
        )
    )
    if not scenario_needed:
        return ScenarioResult(None, evidence_changed)
    if method_day is None:
        snapshot = ForecastSnapshot.objects.defer("raw_payload").get(
            pk=normal["provenance"]["snapshot_id"], job__binding_id=configuration.binding_id
        )
        selected_sources = replay_composition(normal["provenance"], configuration, start, end)
        source_intervals = selected_sources[0].intervals if selected_sources is not None else None
        holds = declared_capacity_holds(incidents, configuration)
        daylight, energy_windows = forecast_daylight(
            configuration,
            start.astimezone(ZoneInfo(configuration.binding.timezone)).date(),
            snapshot_rows(snapshot) if source_intervals is None else source_intervals,
        )
        intervals = power_intervals(
            snapshot,
            configuration,
            source_intervals=source_intervals,
            model_version=normal["model_version"],
        )
        result = _limited_forecast(
            normal,
            configuration,
            intervals,
            operating_limits(incidents, holds),
            (start, end),
            resolution_minutes,
            daylight,
            energy_windows=energy_windows,
            composed=source_intervals is not None,
        )
        changed = not all(holds.values())
    else:
        result = _limited_forecast(
            normal,
            configuration,
            method_day.steps,
            _method_limits(incidents, configuration),
            (start, end),
            resolution_minutes,
            method_day.daylight,
            method=True,
        )
        changed = False
    unknown = changed or any(
        row.available_dc_mw is None
        and row.available_inverter_mw is None
        and row.available_export_mw is None
        for row in incidents
    )
    provenance = normal.get("provenance")
    result["provenance"] = {
        **(provenance if isinstance(provenance, dict) else {}),
        "scenario_policy": SCENARIO_POLICY,
        "evaluated_at": known_at.isoformat(),
        "incident_revision_ids": [row.revision_id for row in incidents],
    }
    result["quality_flags"] = list(
        dict.fromkeys(
            cast(list[str], with_calibration_evidence(normal, evidence_changed)["quality_flags"])
            + result["quality_flags"]
            + ["conditional_on_reported_availability"]
            + (["unknown_outage_impact"] if unknown else [])
            + (["outage_configuration_changed"] if changed else [])
            + (
                ["export_constraint_not_applied_to_ac_generation"]
                if method_day is None
                and configuration.measurement_basis == "ac_generation"
                and any(row.available_export_mw is not None for row in incidents)
                else []
            )
        )
    )
    scenario: dict[str, object] = {
        "evaluated_at": known_at.isoformat(),
        "status": "unknown_impact" if unknown else "estimated",
        "incident_revision_ids": [row.revision_id for row in incidents],
        "incidents": [{**asdict(row), "id": row.incident_id} for row in incidents],
        "result": result,
    }
    return ScenarioResult(scenario, evidence_changed)
