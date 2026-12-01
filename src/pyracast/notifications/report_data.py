from copy import deepcopy
from datetime import date, datetime, timedelta
from typing import Any, NotRequired, TypedDict, cast
from zoneinfo import ZoneInfo

from pyracast.forecasts.faults import CalculationOutOfRangeError, DamagedStoredDataError
from pyracast.forecasts.intraday import PreparedIntradaySource, apply_intraday_source
from pyracast.forecasts.models import ForecastSnapshot
from pyracast.forecasts.sources import snapshot_rows
from pyracast.incidents.evidence import pinned_incidents
from pyracast.irradiance import local_day_bounds
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.sources import composed_report_source
from pyracast.plants.forecasting import (
    calibration_at,
    forecast_daylight,
    forecast_payload,
    power_intervals,
    power_limit,
)
from pyracast.plants.incident_forecasts import (
    MethodDayPower,
    declared_capacity_holds,
    incident_scenario,
    operating_limits,
    with_calibration_evidence,
)
from pyracast.plants.incident_policy import exclusions_changed
from pyracast.plants.issued_forecasts import MethodDay
from pyracast.plants.measurements import production_identity_at
from pyracast.plants.models import CalibrationRun, ForecastSeries, Plant, PlantConfiguration
from pyracast.plants.numerics import PowerInterval, forecast
from pyracast.plants.operating_limits import affected_power
from pyracast.plants.transfer import transfer_model
from pyracast.solar import Daylight


class ReportDay(TypedDict):
    date: str
    normal: dict[str, object] | None
    outage: dict[str, object] | None
    outage_status: str | None
    incident_revision_ids: list[int]
    series: NotRequired[ForecastSeries]
    issue_id: NotRequired[int | None]


class ReportContext(TypedDict):
    plant_id: int | None
    plant_name: str
    configuration_id: int | None
    timezone: str
    collected_at: str | None
    days: list[ReportDay]


def _report_intervals(
    configuration: PlantConfiguration,
    snapshot: ForecastSnapshot,
    day: date,
    normal: dict[str, object],
    revision_ids: list[int],
    source_intervals: tuple[dict[str, Any], ...] | None = None,
) -> list[dict[str, object]]:
    daylight, windows = forecast_daylight(
        configuration,
        day,
        snapshot_rows(snapshot) if source_intervals is None else source_intervals,
    )
    start, end = local_day_bounds(day, configuration.binding.timezone)
    incidents = pinned_incidents(configuration.plant_id, revision_ids)
    limits = operating_limits(incidents, declared_capacity_holds(incidents, configuration))
    intervals = affected_power(
        power_intervals(
            snapshot,
            configuration,
            source_intervals=source_intervals,
            model_version=cast(str, normal["model_version"]),
        ),
        limits,
        dc_capacity_mw=configuration.dc_capacity_mw,
        normal_limit_mw=power_limit(configuration),
        factor=cast(float, normal["factor"]),
        net_export=configuration.measurement_basis == "net_export",
    )
    scoped = tuple(
        PowerInterval(max(row.start, left), min(row.end, right), row.power_mw)
        for row in intervals
        for left, right in windows
        if row.start < right and row.end > left
    )
    scope: list[tuple[datetime, datetime]] = []
    for left, right in sorted((*daylight.windows, *windows)):
        left, right = max(start, left), min(end, right)
        if scope and left <= scope[-1][1]:
            scope[-1] = (scope[-1][0], max(right, scope[-1][1]))
        else:
            scope.append((left, right))
    result: list[dict[str, object]] = []
    cursor = start
    while cursor < end:
        stop = min(cursor + timedelta(hours=1), end)
        for left, right in scope:
            begin, finish = max(cursor, left), min(stop, right)
            if begin < finish:
                payload = forecast(
                    scoped, start=begin, end=finish, resolution_minutes=60, limit_mw=None
                )
                result.extend(cast(list[dict[str, object]], payload["intervals"]))
        cursor = stop
    return result


def _electrical_day(
    configuration: PlantConfiguration,
    snapshot: ForecastSnapshot,
    calibration: CalibrationRun | None,
    day: date,
    known_at: datetime,
    source: PreparedIntradaySource | None,
    *,
    evidence_changed: bool,
) -> ReportDay:
    intervals = source.composition.intervals if source is not None else None
    normal = forecast_payload(
        configuration,
        snapshot,
        calibration,
        day,
        60,
        model_version=transfer_model(configuration, calibration),
        source_intervals=intervals,
    )
    if source is not None:
        apply_intraday_source(normal, source)
    outlook: dict[str, object] = {
        "plant_id": configuration.plant_id,
        "configuration_id": configuration.pk,
        "calibration_id": calibration.pk if calibration else None,
        "result": normal,
    }
    evaluated = incident_scenario(outlook, day, 60, known_at, evidence_changed=evidence_changed)
    scenario = evaluated.scenario
    normal = with_calibration_evidence(normal, evaluated.evidence_changed)
    normal["report_intervals"] = _report_intervals(
        configuration, snapshot, day, normal, [], intervals
    )
    row = ReportDay(
        date=day.isoformat(),
        normal=normal,
        outage=None,
        outage_status=None,
        incident_revision_ids=[],
    )
    if scenario is not None:
        outage = cast(dict[str, object], scenario["result"])
        revision_ids = cast(list[int], scenario["incident_revision_ids"])
        outage["report_intervals"] = _report_intervals(
            configuration, snapshot, day, normal, revision_ids, intervals
        )
        row["outage"] = outage
        row["outage_status"] = cast(str, scenario["status"])
        row["incident_revision_ids"] = revision_ids
    return row


def report_plant(delivery: NotificationDelivery) -> Plant | None:
    return Plant.objects.filter(
        region_id=delivery.schedule.region_id,
        region__tenant_id=delivery.binding.region.tenant_id,
    ).first()


def _method_day(day: date, selection: MethodDay, known_at: datetime) -> ReportDay:
    issue = selection.issue
    row = ReportDay(
        date=day.isoformat(),
        normal=None,
        outage=None,
        outage_status=None,
        incident_revision_ids=[],
        series=selection.series,
        issue_id=issue.pk if issue else None,
    )
    if issue is None:
        return row
    normal = deepcopy(cast(dict[str, dict[str, Any]], issue.payloads)["60"])
    daylight = normal["daylight"]
    method_day = MethodDayPower(
        tuple(
            PowerInterval(
                datetime.fromisoformat(step["start"]),
                datetime.fromisoformat(step["end"]),
                step["power_mw"],
            )
            for step in cast(list[dict[str, Any]], issue.steps)
        ),
        Daylight(
            tuple(
                (datetime.fromisoformat(window["start"]), datetime.fromisoformat(window["end"]))
                for window in daylight["windows"]
            ),
            datetime.fromisoformat(daylight["sunrise"])
            if daylight["sunrise"] is not None
            else None,
            datetime.fromisoformat(daylight["sunset"]) if daylight["sunset"] is not None else None,
            daylight["status"],
        ),
    )
    row["normal"] = normal
    scenario = incident_scenario(
        {
            "plant_id": issue.plant_id,
            "configuration_id": issue.configuration_id,
            "calibration_id": None,
            "result": normal,
        },
        day,
        60,
        known_at,
        evidence_changed=False,
        method_day=method_day,
    ).scenario
    if scenario is not None:
        row["outage"] = cast(dict[str, object], scenario["result"])
        row["outage_status"] = cast(str, scenario["status"])
        row["incident_revision_ids"] = cast(list[int], scenario["incident_revision_ids"])
    return row


def saved_report_context(
    delivery: NotificationDelivery,
    *,
    known_at: datetime | None = None,
    available_at: datetime | None = None,
    methods: dict[date, MethodDay] | None = None,
    plant: Plant | None = None,
) -> dict[str, object]:
    binding = delivery.binding
    cutoff = known_at or delivery.scheduled_for
    today = delivery.scheduled_for.astimezone(ZoneInfo(binding.timezone)).date()
    methods = methods or {}
    plant = plant if plant is not None else report_plant(delivery)
    configuration = (
        PlantConfiguration.objects.select_related("binding", "plant")
        .filter(
            pk=plant.current_configuration_id,
            plant=plant,
            binding=binding,
            created_at__lte=cutoff,
        )
        .first()
        if plant is not None and plant.current_configuration_id is not None
        else None
    )
    tomorrow_method = methods.get(today + timedelta(days=1))
    if tomorrow_method is None:
        collected_at = delivery.snapshot.collected_at if delivery.snapshot else None
    else:
        collected_at = tomorrow_method.issue.issued_at if tomorrow_method.issue else None
    context = ReportContext(
        plant_id=plant.pk if plant else None,
        plant_name=plant.name if plant else delivery.schedule.region.name,
        configuration_id=configuration.pk if configuration else None,
        timezone=binding.timezone,
        collected_at=collected_at.isoformat() if collected_at is not None else None,
        days=[],
    )
    calibration = (
        calibration_at(configuration, cutoff) if configuration and len(methods) < 2 else None
    )
    if calibration is not None and not production_identity_at(calibration, cutoff):
        calibration = None
    evidence_changed = calibration is not None and exclusions_changed(calibration, cutoff)
    snapshot = delivery.snapshot
    for offset in (0, 1):
        day = today + timedelta(days=offset)
        if day in methods:
            context["days"].append(_method_day(day, methods[day], cutoff))
            continue
        row = ReportDay(
            date=day.isoformat(),
            normal=None,
            outage=None,
            outage_status=None,
            incident_revision_ids=[],
        )
        if configuration is not None:
            try:
                source = (
                    composed_report_source(delivery, day, available_at or cutoff)
                    if offset == 0
                    else None
                )
                day_snapshot = source.snapshot if source is not None else snapshot
                if (
                    day_snapshot is None
                    or day_snapshot.binding_id != binding.pk
                    or (offset == 1 and day_snapshot.source_kind != "forecast")
                ):
                    context["days"].append(row)
                    continue
                row = _electrical_day(
                    configuration,
                    day_snapshot,
                    calibration,
                    day,
                    cutoff,
                    source,
                    evidence_changed=evidence_changed,
                )
            except DamagedStoredDataError, CalculationOutOfRangeError:
                # A damaged acquisition cannot become a plausible electrical estimate.
                pass
        context["days"].append(row)
    return cast(dict[str, object], context)
