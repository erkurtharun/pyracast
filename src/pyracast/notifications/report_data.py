from collections.abc import Mapping
from copy import deepcopy
from datetime import date, datetime, timedelta
from typing import Any, TypedDict, cast
from zoneinfo import ZoneInfo

from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.incident_forecasts import MethodDayPower, incident_scenario
from pyracast.plants.issued_forecasts import Issued
from pyracast.plants.models import Plant
from pyracast.plants.numerics import PowerInterval
from pyracast.solar import Daylight


class ReportDay(TypedDict):
    date: str
    normal: dict[str, object] | None
    outage: dict[str, object] | None
    outage_status: str | None
    incident_revision_ids: list[int]
    issue_id: int | None


class ReportContext(TypedDict):
    plant_id: int | None
    plant_name: str
    timezone: str
    collected_at: str | None
    days: list[ReportDay]


def report_plant(delivery: NotificationDelivery) -> Plant | None:
    return Plant.objects.filter(
        region_id=delivery.schedule.region_id,
        region__tenant_id=delivery.binding.region.tenant_id,
    ).first()


def _issued_day(day: date, issued: Issued | None, known_at: datetime) -> ReportDay:
    issue = issued.issue if issued is not None else None
    row = ReportDay(
        date=day.isoformat(),
        normal=None,
        outage=None,
        outage_status=None,
        incident_revision_ids=[],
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


def report_context(
    delivery: NotificationDelivery, days: Mapping[date, Issued], *, plant: Plant | None
) -> dict[str, object]:
    timezone = delivery.binding.timezone
    slot = delivery.scheduled_for
    today = slot.astimezone(ZoneInfo(timezone)).date()
    tomorrow = today + timedelta(days=1)
    tomorrow_issued = days.get(tomorrow)
    context = ReportContext(
        plant_id=plant.pk if plant is not None else None,
        plant_name=plant.name if plant is not None else delivery.schedule.region.name,
        timezone=timezone,
        collected_at=tomorrow_issued.issue.issued_at.isoformat() if tomorrow_issued else None,
        days=[_issued_day(day, days.get(day), slot) for day in (today, tomorrow)],
    )
    return cast(dict[str, object], context)
