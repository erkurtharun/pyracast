import socket
from datetime import date, datetime, timedelta

import pytest
from django.conf import LazySettings

from pyracast.irradiance import local_day_bounds
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.models import (
    ForecastSeries,
    MethodIssue,
    Plant,
    PlantMethodFacts,
    PublishedSeries,
)
from tests.support.domain import System
from tests.support.hosted_weather import refuse_socket
from tests.support.method_issues import enroll
from tests.support.notification_report_data import report_delivery
from tests.support.notifications import LOCAL_MAIL, SLOT

METHOD = ForecastSeries.OPEN_BLEND_V2
TODAY = SLOT.date()
TOMORROW = TODAY + timedelta(days=1)
HOUR = timedelta(hours=1)


@pytest.fixture(autouse=True)
def local_mail(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> None:
    monkeypatch.setattr(socket.socket, "connect", refuse_socket)
    settings.MAILERS = LOCAL_MAIL


@pytest.fixture
def method_email(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[System, Plant, NotificationDelivery, PlantMethodFacts]:
    system, plant, delivery = report_delivery(monkeypatch)
    return system, plant, delivery, enroll(system, plant, monkeypatch)


def publish(
    system: System,
    plant: Plant,
    first: date,
    series: ForecastSeries = METHOD,
    *,
    at: datetime = SLOT,
) -> None:
    PublishedSeries.objects.create(
        plant=plant,
        series=series,
        first_day=first,
        recorded_at=at,
        actor=system.admin,
        reason="Publish this series",
    )


def issue(
    facts: PlantMethodFacts,
    day: date,
    slot: datetime,
    power: float,
    *,
    delay: timedelta = timedelta(),
    mode: str = "paid",
    status: str = "issued",
    continuous_daylight: bool = False,
) -> MethodIssue:
    start, end = local_day_bounds(day, "Europe/Istanbul")
    daylight_start = start if continuous_daylight else start + 9 * HOUR
    daylight_end = end if continuous_daylight else daylight_start + 2 * HOUR
    energy = ((daylight_end - daylight_start) / HOUR) * power
    rows = []
    steps = []
    for offset in range(24):
        left = start + offset * HOUR
        right = left + HOUR
        value = power if daylight_start <= left < daylight_end else 0.0
        step = {"start": left.isoformat(), "end": right.isoformat()}
        steps.append({**step, "power_mw": value, "source": "blend"})
        rows.append({**step, "energy_mwh": value, "complete": True})
    window = {"start": daylight_start.isoformat(), "end": daylight_end.isoformat()}
    normal = {
        "intervals": rows,
        "complete": True,
        "energy_mwh": energy,
        "daylight": {
            "windows": [window],
            "energy_mwh": energy,
            "coverage_fraction": 1.0,
            "status": "polar_day" if continuous_daylight else "normal",
            "sunrise": None if continuous_daylight else window["start"],
            "sunset": None if continuous_daylight else window["end"],
        },
        "provenance": {"series": METHOD.value},
        "limit_mw": 100.0,
        "factor": 1.0,
        "configuration": {},
        "model_version": METHOD.value,
        "quality_flags": [],
    }
    return MethodIssue.objects.create(
        plant_id=facts.plant_id,
        facts=facts,
        configuration_id=facts.plant.current_configuration_id,
        target_date=day,
        slot_at=slot,
        issued_at=slot + delay,
        cutoff_at=start + 16 * HOUR,
        version=METHOD,
        mode=mode,
        status=status,
        payloads={"60": normal} if status == "issued" else None,
        outage_scenarios={} if status == "issued" else None,
        steps=steps if status == "issued" else None,
    )
