import socket
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

import httpx
import pytest
from django.conf import LazySettings
from django.utils import timezone

from pyracast.forecasts.models import CollectionSchedule
from pyracast.irradiance import local_day_bounds
from pyracast.plants.models import MountingType, Plant, PlantConfiguration
from tests.support.domain import NOW, System, provider_key
from tests.support.hosted_weather import recorded_history, refuse_socket
from tests.support.plant_operations import make_plant

if TYPE_CHECKING:
    from pyracast.forecast_method.contract import DayStatus, MethodInput, MethodOutput
    from pyracast.method_forecasts.models import MethodSlotJob
    from pyracast.plants.models import PlantMethodFacts

SLOT = datetime(2026, 11, 28, 6, 50, tzinfo=UTC)
HISTORY_FROM = date(2025, 11, 1)
VERSION = "open-blend-v2"
FACTS = [
    {"first_day": "2025-11-01", "dc_mw": 92.0, "export_limit_mw": 70.0},
    {"first_day": "2026-11-30", "dc_mw": 100.0, "export_limit_mw": 76.0},
]


def neutral_plant(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant]:
    system, plant = make_plant(monkeypatch)
    system.region.latitude = 39.0
    system.region.longitude = 35.0
    system.region.save(update_fields=("latitude", "longitude"))
    system.binding.latitude = 39.0
    system.binding.longitude = 35.0
    system.binding.save(update_fields=("latitude", "longitude"))
    assert plant.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
        mounting_type=MountingType.TRACKING
    )
    return system, plant


def scheduled_neutral_plant(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant]:
    system, plant = neutral_plant(monkeypatch)
    CollectionSchedule.objects.create(region=system.region, times=["09:50"], effective_from=NOW)
    return system, plant


def enroll(
    system: System,
    plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    *,
    at: datetime = SLOT - timedelta(days=4),
) -> PlantMethodFacts:
    from pyracast.plants.models import PlantMethodFacts

    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: at)
        return PlantMethodFacts.objects.create(
            plant=plant,
            revision=1,
            altitude_m=1000,
            history_from=HISTORY_FROM,
            facts=FACTS,
            recorded_at=at,
            actor=system.admin,
            reason="Use the dated capacity declaration",
        )


def recorded_access(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> None:
    monkeypatch.setattr(socket.socket, "connect", refuse_socket)
    settings.PYRACAST_OPENMETEO_API_KEY = provider_key("WEATHER")
    settings.DEBUG = True


def pending_slot(plant: Plant, at: datetime = SLOT) -> MethodSlotJob:
    from pyracast.method_forecasts.models import MethodSlotJob

    return MethodSlotJob.objects.create(plant=plant, slot_at=at, available_at=at)


def weather_transport(
    monkeypatch: pytest.MonkeyPatch,
    answer: Callable[[httpx.Request], httpx.Response] = recorded_history,
) -> list[httpx.Request]:
    from pyracast.openmeteo.client import open_client

    received: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        received.append(request)
        return answer(request)

    def client(_transport: httpx.BaseTransport | None) -> httpx.Client:
        return open_client(httpx.MockTransport(respond))

    monkeypatch.setattr("pyracast.openmeteo.fetch.open_client", client)
    return received


def fake_version(
    monkeypatch: pytest.MonkeyPatch,
    *,
    status: DayStatus = "issued",
    before_return: Callable[[], None] | None = None,
) -> list[MethodInput]:
    from pyracast.forecast_method.contract import (
        DayDiagnostics,
        DayForecast,
        HourForecast,
        Member,
        MethodOutput,
    )
    from pyracast.method_forecasts import issue

    used = (Member.ICON_GLOBAL, Member.GFS)
    recorded: list[MethodInput] = []

    def hours(day: date, inputs: MethodInput) -> Iterator[HourForecast]:
        start, end = local_day_bounds(day, inputs.plant.timezone)
        capacity = next(
            fact.export_limit_mw
            for fact in reversed(inputs.plant.facts_by_date)
            if fact.first_day <= day
        )
        hour = start
        while hour < end:
            index = (hour - start) // timedelta(hours=1)
            yield HourForecast(hour, capacity if 9 <= index < 15 else 0, "blend")
            hour += timedelta(hours=1)

    def forecast(version: str, inputs: MethodInput) -> MethodOutput:
        recorded.append(inputs)
        if before_return is not None:
            before_return()
        diagnostics = DayDiagnostics(dict.fromkeys(used, 1.0), dict.fromkeys(used), 420, 400, 30)
        return MethodOutput(
            version,
            tuple(
                DayForecast(
                    day,
                    status,
                    used,
                    tuple(hours(day, inputs)) if status == "issued" else (),
                    diagnostics,
                )
                for day in inputs.target_days
            ),
        )

    monkeypatch.setattr(issue, "VERSIONS", {VERSION: forecast})
    monkeypatch.setattr(issue, "forecast", forecast)
    return recorded
