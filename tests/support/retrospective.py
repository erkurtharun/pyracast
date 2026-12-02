from datetime import UTC, date, datetime, timedelta

import pytest
from django.utils import timezone

from pyracast.forecast_method.contract import Member
from pyracast.forecasts.models import CollectionSchedule
from pyracast.hosted_weather.models import HostedRun
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, Plant, PlantMethodFacts
from tests.support.domain import System
from tests.support.method_issues import VERSION, enroll, neutral_plant

NOW = datetime(2026, 12, 1, 10, tzinfo=UTC)
DAY = date(2026, 11, 24)
TIMES = ("08:50", "09:50")
SLOT = datetime(2026, 11, 23, 6, 50, tzinfo=UTC)


def retrospective_plant(
    monkeypatch: pytest.MonkeyPatch, *, times: tuple[str, ...] = TIMES
) -> tuple[System, Plant, PlantMethodFacts]:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=NOW)
    CollectionSchedule.objects.update_or_create(
        region=system.region,
        defaults={"times": list(times), "enabled": True, "effective_from": NOW},
    )
    plant.refresh_from_db()
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    return system, plant, facts


def held_run(
    start: datetime,
    *,
    fetched_at: datetime,
    member: Member = Member.ICON_GLOBAL,
    fixed: bool = False,
    cell_latitude: float = 39,
    elevation_m: float = 1000,
) -> HostedRun:
    count = 24 if fixed else 72
    return HostedRun.objects.create(
        model=member,
        kind="fixed_24h" if fixed else "single_run",
        first_hour=start,
        run_time=None if fixed else start,
        hour_count=count,
        latitude=39,
        longitude=35,
        mode="paid",
        cell_latitude=cell_latitude,
        cell_longitude=35,
        elevation_m=elevation_m,
        ghi=[400.0] * count,
        dni=[500.0] * count,
        dhi=[100.0] * count,
        temperature_2m=[15.0] * count,
        wind_speed_10m=[2.0] * count,
        request={},
        fetched_at=fetched_at,
        sha256="f" * 64,
    )


def held_issue(
    facts: PlantMethodFacts,
    *,
    day: date = DAY,
    slot: datetime = SLOT,
    origin: MethodIssueOrigin = MethodIssueOrigin.RETROSPECTIVE,
    inputs: dict[str, object] | None = None,
    issued_at: datetime = NOW,
    cutoff_at: datetime | None = None,
    reference_at: datetime | None = None,
) -> MethodIssue:
    return MethodIssue.objects.create(
        plant=facts.plant,
        configuration=facts.plant.current_configuration,
        facts=facts,
        version=VERSION,
        slot_at=slot,
        reference_at=reference_at if reference_at is not None else slot,
        target_date=day,
        cutoff_at=cutoff_at if cutoff_at is not None else slot + timedelta(days=1),
        issued_at=issued_at,
        mode="paid",
        origin=origin,
        status="issued",
        inputs={} if inputs is None else inputs,
        payloads={"30": {}, "60": {}},
        outage_scenarios={"30": {}, "60": {}},
        steps=[{}],
    )
