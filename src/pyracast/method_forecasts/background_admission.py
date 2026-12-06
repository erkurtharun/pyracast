from datetime import datetime
from enum import StrEnum

from django.db.models import Q

from pyracast.background.clock import Clock
from pyracast.background.deadlines import DISPATCH_RESERVATION
from pyracast.background.lease import holding
from pyracast.hosted_weather.models import WeatherHistoryLoad, WeatherHistoryStatus
from pyracast.metering.models import EpiasCollectionJob, EpiasJobStatus
from pyracast.plants.models import Plant

from .models import RetrospectiveUnit, UnitStatus
from .retrospective_throttle import in_update_window, live_priority


class BackgroundKind(StrEnum):
    WEATHER = "weather"
    PRODUCTION = "production"
    PAST_DAY = "past_day"


def unit_in_flight(now: datetime, *, exclude: tuple[BackgroundKind, int] | None = None) -> bool:
    recently_dispatched = Q(dispatched_at__gt=now - DISPATCH_RESERVATION)
    units = RetrospectiveUnit.objects.filter(holding(UnitStatus.RUNNING, now) | recently_dispatched)
    production = EpiasCollectionJob.objects.filter(
        holding(EpiasJobStatus.RUNNING, now)
        | (recently_dispatched & Q(status=EpiasJobStatus.PENDING)),
        background=True,
    )
    weather = WeatherHistoryLoad.objects.filter(
        holding(WeatherHistoryStatus.LOADING, now) | recently_dispatched | Q(fenced_until__gt=now)
    )
    if exclude is not None:
        kind, identifier = exclude
        match kind:
            case BackgroundKind.PAST_DAY:
                units = units.exclude(pk=identifier)
            case BackgroundKind.PRODUCTION:
                production = production.exclude(pk=identifier)
            case BackgroundKind.WEATHER:
                weather = weather.exclude(pk=identifier)
    return units.exists() or production.exists() or weather.exists()


def quiet(now: datetime) -> bool:
    return not unit_in_flight(now) and not live_priority(now)


def may_claim_background(now: datetime, kind: BackgroundKind, job_id: int) -> bool:
    return not live_priority(now) and not unit_in_flight(now, exclude=(kind, job_id))


def admit_production(job_id: int, now: datetime) -> bool:
    clock = Clock(now)
    return may_claim_background(now, BackgroundKind.PRODUCTION, job_id) and not in_update_window(
        clock.now()
    )


def mark_background_served(plant_id: int, now: datetime) -> None:
    Plant.objects.filter(pk=plant_id).update(last_background_served_at=now)
