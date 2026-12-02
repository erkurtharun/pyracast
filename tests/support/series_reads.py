from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from itertools import product
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.test import Client

from pyracast.forecast_method.contract import Member
from pyracast.forecasts.models import ForecastSnapshot
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.plants.forecasting import configuration_payload
from pyracast.plants.models import (
    CalibrationActivation,
    ForecastSeries,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantMethodFacts,
    ProductionObservation,
    PublishedSeries,
)
from pyracast.plants.numerics import PowerInterval, forecast
from pyracast.solar import daylight_window
from tests.support.domain import NOW, System
from tests.support.method_issues import enroll, neutral_plant
from tests.support.performance_history import activated_calibration, estimated_actuals
from tests.support.plant_operations import publish_snapshot, snapshot_for

TODAY = NOW.date()
HOUR = timedelta(hours=1)
METHOD = ForecastSeries.OPEN_BLEND_V2
MEMBERS = [member.value for member in Member]


def add_method_history(read: SeriesReads, offsets: Sequence[int], copies: range) -> None:
    first = min(offsets)
    for copy in copies:
        read.publish(first - copy - 1, at=NOW - timedelta(days=copy + 1))
        for offset in offsets:
            start, _ = local_day_bounds(local_day(offset), read.system.binding.timezone)
            latest = min(NOW - HOUR, start - HOUR)
            older = latest - timedelta(minutes=copy + 1)
            read.issue(offset, slot_at=older, issued_at=older)
            skipped = older - HOUR
            read.issue(
                offset, slot_at=skipped, issued_at=skipped, status=MethodIssueStatus.MISSING_HOURS
            )
            if offset < 0:
                read.retrospective(offset, time(1, copy))


def local_day(offset: int) -> date:
    return TODAY + timedelta(days=offset)


@dataclass(frozen=True)
class SeriesReads:
    system: System
    plant: Plant
    facts: PlantMethodFacts
    client: Client

    def path(self, endpoint: str) -> str:
        return (
            f"/api/tenants/{self.system.tenant.pk}/regions/{self.system.region.pk}"
            f"/plants/{self.plant.pk}/{endpoint}/"
        )

    def read(self, endpoint: str, **query: str | int) -> dict[str, Any]:
        response = self.client.get(self.path(endpoint), query)
        assert response.status_code == 200, response.json()
        body: dict[str, Any] = response.json()
        return body

    def forecast(self, offset: int, resolution: int = 60, **query: str | int) -> dict[str, Any]:
        return self.read(
            "forecast", date=local_day(offset).isoformat(), resolution_minutes=resolution, **query
        )

    def compare(self, first: int, last: int, **query: str | int) -> list[dict[str, Any]]:
        days: list[dict[str, Any]] = self.read(
            "performance",
            start_date=local_day(first).isoformat(),
            end_date=local_day(last).isoformat(),
            **query,
        )["days"]
        return days

    def publish(self, first: int, series: ForecastSeries = METHOD, at: datetime = NOW) -> None:
        PublishedSeries.objects.create(
            plant=self.plant,
            series=series,
            first_day=local_day(first),
            recorded_at=at,
            actor=self.system.admin,
            reason="Select the published series",
        )

    def snapshot(self, offset: int) -> ForecastSnapshot:
        day = local_day(offset)
        start, _ = local_day_bounds(day, self.system.binding.timezone)
        return publish_snapshot(
            snapshot_for(self.system, day, power_kw=0.4, collected_at=min(NOW, start) - 12 * HOUR)
        )

    def outage(self, export_mw: float | None = 50) -> PlantIncident:
        return save_incident(
            self.system.member,
            self.system.tenant.pk,
            self.system.region.pk,
            self.plant.pk,
            kind="grid",
            title="Export restriction",
            notes="",
            starts_at=NOW - timedelta(days=4),
            ends_at=None,
            available_dc_mw=None,
            available_inverter_mw=None,
            available_export_mw=export_mw,
        )

    def seed_readings(self) -> dict[str, dict[int, str]]:
        snapshots = {self.snapshot(offset).pk: f"forecast-{offset}" for offset in (-2, -1, 0, 1, 2)}
        configuration = self.plant.current_configuration
        assert configuration is not None
        calibration = activated_calibration(
            self.system, configuration, 0.8, local_day(-20), NOW - timedelta(days=10)
        )
        actuals = estimated_actuals(self.system, local_day(-1), 0.25, NOW - HOUR)
        snapshots[actuals.pk] = "satellite-yesterday"
        for offset in (-4, -3, -2, -1):
            self.meter(offset)
        activation = CalibrationActivation.objects.get(plant=self.plant, calibration=calibration)
        return {
            "plant_id": {self.plant.pk: "plant"},
            "region_id": {self.system.region.pk: "region"},
            "binding_id": {self.system.binding.pk: "binding"},
            "configuration_id": {configuration.pk: "configuration"},
            "declared_configuration_id": {configuration.pk: "configuration"},
            "snapshot_id": snapshots,
            "forecast_id": snapshots,
            "source_snapshot_id": snapshots,
            "issuance_id": {
                pk: snapshots[snapshot]
                for pk, snapshot in self.plant.forecastissuance_set.values_list("pk", "snapshot_id")
            },
            "calibration_id": {calibration.pk: "calibration"},
            "activation_id": {activation.pk: "activation"},
            "actor_id": {self.system.member.pk: "member"},
        }

    def meter(
        self, offset: int, energy_mwh: float = 20, *, by_hour: Mapping[int, float] | None = None
    ) -> None:
        start, _ = local_day_bounds(local_day(offset), self.system.binding.timezone)
        configuration_id = self.plant.current_configuration_id
        assert configuration_id is not None
        ProductionObservation.objects.bulk_create(
            ProductionObservation(
                plant=self.plant,
                configuration_id=configuration_id,
                starts_at=start + hour * HOUR,
                ends_at=start + (hour + 1) * HOUR,
                energy_mwh=by_hour.get(hour, energy_mwh) if by_hour is not None else energy_mwh,
                recorded_by=self.system.member,
                source="meter",
            )
            for hour in range(24)
        )

    def issue(
        self,
        offset: int,
        *,
        pk: int | None = None,
        issued_at: datetime | None = None,
        slot_at: datetime | None = None,
        cutoff_at: datetime | None = None,
        power_mw: float = 120,
        mode: str = "paid",
        status: MethodIssueStatus = MethodIssueStatus.ISSUED,
        damage: bool = False,
        missing_interval_start: bool = False,
        repeated_hour: int | None = None,
        missing_hour_energy: int | None = None,
        partial: bool = False,
        frozen: bool = False,
    ) -> MethodIssue:
        day = local_day(offset)
        configuration = self.plant.current_configuration
        assert configuration is not None
        start, _ = local_day_bounds(day, configuration.binding.timezone)
        declared_at = issued_at or min(NOW - HOUR, start - HOUR)
        scheduled_at = slot_at or declared_at
        payloads, scenarios, steps = (
            self._payloads(
                day,
                slot_at=scheduled_at,
                issued_at=declared_at,
                damage=damage,
                partial=partial,
                frozen=frozen,
                power_mw=power_mw,
            )
            if status is MethodIssueStatus.ISSUED
            else (None, None, None)
        )
        if missing_interval_start:
            assert payloads is not None
            del payloads["60"]["intervals"][0]["start"]
        if repeated_hour is not None:
            assert payloads is not None
            intervals = payloads["60"]["intervals"]
            intervals.append(intervals[repeated_hour].copy())
        if missing_hour_energy is not None:
            assert payloads is not None
            payloads["60"]["intervals"][missing_hour_energy]["energy_mwh"] = None
        return MethodIssue.objects.create(
            pk=pk,
            plant=self.plant,
            facts=self.facts,
            configuration=configuration,
            version=METHOD,
            target_date=day,
            slot_at=scheduled_at,
            issued_at=declared_at,
            cutoff_at=cutoff_at or start + 6 * HOUR,
            mode=mode,
            status=status,
            payloads=payloads,
            outage_scenarios=scenarios,
            steps=steps,
            inputs={"test_internal": "private"},
            diagnostics={"members": MEMBERS, "test_internal": "private"},
        )

    def retrospective(
        self, offset: int, clock: time, *, calculated_at: datetime | None = None
    ) -> MethodIssue:
        day = local_day(offset)
        configuration = self.plant.current_configuration
        assert configuration is not None
        zone = configuration.binding.timezone
        slot = datetime.combine(day - timedelta(days=1), clock, ZoneInfo(zone))
        start, _ = local_day_bounds(day, zone)
        issued_at = calculated_at or NOW
        payloads, scenarios, steps = self._payloads(
            day, slot_at=slot, issued_at=issued_at, damage=False, partial=False, frozen=False
        )
        return MethodIssue.objects.create(
            plant=self.plant,
            facts=self.facts,
            configuration=configuration,
            version=METHOD,
            target_date=day,
            slot_at=slot,
            issued_at=issued_at,
            cutoff_at=start + 6 * HOUR,
            mode="paid",
            origin=MethodIssueOrigin.RETROSPECTIVE,
            status=MethodIssueStatus.ISSUED,
            payloads=payloads,
            outage_scenarios=scenarios,
            steps=steps,
            inputs={"test_internal": "private"},
            diagnostics={"members": MEMBERS, "test_internal": "private"},
        )

    def _payloads(
        self,
        day: date,
        *,
        slot_at: datetime,
        issued_at: datetime,
        damage: bool,
        partial: bool,
        frozen: bool,
        power_mw: float = 120,
    ) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, object]]]:
        configuration = self.plant.current_configuration
        assert configuration is not None
        binding = configuration.binding
        start, end = local_day_bounds(day, binding.timezone)
        daylight = daylight_window(day, binding.timezone, binding.latitude, binding.longitude)
        steps = tuple(
            PowerInterval(start + hour * HOUR, start + (hour + 1) * HOUR, power_mw)
            for hour in range((end - start) // HOUR)
        )
        common = {
            "configuration": configuration_payload(configuration),
            "model_version": METHOD.value,
            "provenance": {
                "series": METHOD.value,
                "slot_at": slot_at.isoformat(),
                "issued_at": issued_at.isoformat(),
                "members": MEMBERS,
            },
        }

        def result(resolution: int, limit: float) -> dict[str, Any]:
            return (
                forecast(
                    steps if not partial else steps[:2],
                    start=start,
                    end=end,
                    resolution_minutes=resolution,
                    limit_mw=limit,
                    daylight=daylight,
                )
                | common
            )

        payloads: dict[str, Any] = {
            str(resolution): result(resolution, 76) for resolution in (30, 60)
        }
        if damage:
            payloads["60"]["intervals"] = "damaged"
        scenarios = {
            str(resolution): (
                {
                    "status": "estimated",
                    "evaluated_at": issued_at.isoformat(),
                    "incident_revision_ids": [],
                    "incidents": [],
                    "result": result(resolution, 35),
                }
                if frozen
                else None
            )
            for resolution in (30, 60)
        }
        return (
            payloads,
            scenarios,
            [
                {
                    "start": step.start.isoformat(),
                    "end": step.end.isoformat(),
                    "power_mw": step.power_mw,
                    "source": "blend",
                }
                for step in steps
            ],
        )


@pytest.fixture(name="series_reads")
def series_reads_fixture(monkeypatch: pytest.MonkeyPatch) -> SeriesReads:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=NOW - timedelta(days=10))
    client = Client()
    client.force_login(system.member)
    return SeriesReads(system, plant, facts, client)


def days_by_date(read: SeriesReads) -> dict[str, dict[str, Any]]:
    return {day["date"]: day for day in read.read("days")["forecast"]}


def answers(read: SeriesReads) -> dict[str, Any]:
    forecast_answers = {
        f"{offset}/{resolution}/{mode}": read.forecast(
            offset, resolution, **({"selection_mode": mode} if mode == "best" else {})
        )
        for offset, resolution in product((-3, -1, 0, 1, 2), (30, 60))
        for mode in (("auto", "best") if offset < 0 else ("auto",))
    }
    tomorrow = forecast_answers["1/60/auto"]["selection"]
    if tomorrow is not None and tomorrow["options"]:
        forecast_answers["1/60/selected"] = read.forecast(
            1, forecast_id=tomorrow["options"][0]["forecast_id"]
        )
    return {
        "forecast": forecast_answers,
        "days": read.read("days"),
        "comparison": {
            "forecast": read.read(
                "performance",
                start_date=local_day(-10).isoformat(),
                end_date=local_day(-1).isoformat(),
            ),
        },
    }
