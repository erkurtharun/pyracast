import logging
from dataclasses import dataclass
from datetime import date, datetime

from django.db import transaction
from django.db.models import Exists, F, OuterRef, QuerySet
from django.utils import timezone

from pyracast.background.deadlines import LEASE
from pyracast.background.failures import BACK_OFF, Deferrals, ItemsFailedError, isolate
from pyracast.hosted_weather.models import (
    OPEN_WEATHER_HISTORY_STATUSES,
    HostedRun,
    WeatherHistoryLoad,
)
from pyracast.hosted_weather.plan import history_horizon, publication_boundary
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.irradiance import local_day_bounds
from pyracast.openmeteo.access import Mode
from pyracast.plants.models import MountingType, Plant
from pyracast.regions.models import approved_at_current_revision
from pyracast.update_clock import QUALIFIED_ZONES

from .retrospective_throttle import live_priority, update_windows
from .weather_history_eligibility import (
    HistorySite,
    MeterEvidence,
    history_site,
    manual_days,
    meter_evidence,
)
from .weather_history_planning import WeatherScope, delivery_scope, quote_scope
from .weather_history_state import cancel_load, lock_history_plant

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _ManualEvidence:
    site: HistorySite
    observation_id: int | None
    incidents: tuple[int, ...]
    days: frozenset[date]


@dataclass(frozen=True, slots=True)
class _NoWork:
    site: HistorySite
    meter: MeterEvidence
    last_acquisition: int | None
    reconsider_at: datetime


@dataclass(frozen=True, slots=True)
class _PlantIdentity:
    plant_id: int
    region_id: int
    tenant_id: int


class _Planner:
    def __init__(self) -> None:
        self.last_plant_id = 0
        self.manual: dict[int, _ManualEvidence] = {}
        self.no_work: dict[int, _NoWork] = {}
        self.failures = Deferrals(BACK_OFF)

    def candidate(self, now: datetime) -> _PlantIdentity | None:
        eligible = _eligible_plants()
        tracked = self.manual.keys() | self.no_work.keys()
        active = set(eligible.filter(pk__in=tracked).values_list("pk", flat=True))
        self.manual = {pk: evidence for pk, evidence in self.manual.items() if pk in active}
        self.no_work = {
            pk: decision
            for pk, decision in self.no_work.items()
            if pk in active and decision.reconsider_at > now
        }
        pending = (
            eligible.filter(~Exists(_open_loads().filter(plant_id=OuterRef("pk"))))
            .exclude(pk__in=self.failures.active(now))
            .order_by("pk")
            .values_list("pk", "region_id", "region__tenant_id")
        )
        selected = pending.filter(pk__gt=self.last_plant_id).first() or pending.first()
        if selected is None:
            return None
        self.last_plant_id = selected[0]
        return _PlantIdentity(*selected)

    def manual_days(
        self, plant: Plant, site: HistorySite, evidence: MeterEvidence, now: datetime
    ) -> frozenset[date]:
        previous = self.manual.get(plant.pk)
        if previous is not None and (
            previous.site,
            previous.observation_id,
            previous.incidents,
        ) == (site, evidence.observation_id, evidence.incident_revisions):
            return previous.days
        days = manual_days(plant, site, evidence, now)
        self.manual[plant.pk] = _ManualEvidence(
            site, evidence.observation_id, evidence.incident_revisions, days
        )
        return days

    def reconcile(self, candidate: _PlantIdentity, now: datetime) -> None:
        with transaction.atomic():
            plant = lock_history_plant(candidate.tenant_id, candidate.region_id, candidate.plant_id)
            if plant is None or _open_loads().filter(plant=plant).exists():
                return
            now = _fresh_time(now)
            if not _quiet_for_planning(now) or (site := history_site(plant, now)) is None:
                return
            meter = meter_evidence(plant, site, now)
            days = self.manual_days(plant, site, meter, now) | meter.expected
            point = site.point
            lat, lon = coordinate_decimal(point.latitude), coordinate_decimal(point.longitude)
            last_acquisition = (
                HostedRun.objects.filter(latitude=lat, longitude=lon, mode=Mode.PAID)
                .order_by("-pk")
                .values_list("pk", flat=True)
                .first()
                if days
                else None
            )
            previous = self.no_work.get(plant.pk)
            if previous is not None and (
                previous.site,
                previous.meter,
                previous.last_acquisition,
            ) == (site, meter, last_acquisition):
                return
            if not _quiet_for_planning(_fresh_time(now)):
                return
            quote = quote_scope(WeatherScope(site, days), plant.pk, now)
            if quote.keys and quote.first_day is not None:
                WeatherHistoryLoad.objects.create(
                    plant=plant,
                    region_revision=site.revision,
                    latitude=lat,
                    longitude=lon,
                    mode=Mode.PAID,
                    first_day=quote.first_day,
                    until=history_horizon(now),
                    production_days=sorted(days),
                    planned=quote.planned,
                    created_at=now,
                )
                self.no_work.pop(plant.pk, None)
                return
            _, publication = publication_boundary(now)
            _, midnight = local_day_bounds(site.today, site.zone.key)
            reconsider_at = min(publication, midnight, quote.deferred_until or midnight)
            self.no_work[plant.pk] = _NoWork(site, meter, last_acquisition, reconsider_at)


_planner = _Planner()


def _eligible_plants() -> QuerySet[Plant]:
    return Plant.objects.active().filter(
        approved_at_current_revision("region__"),
        region__timezone__in=QUALIFIED_ZONES,
        current_configuration__region_revision=F("region__revision"),
        current_configuration__mounting_type=MountingType.TRACKING,
    )


def _open_loads() -> QuerySet[WeatherHistoryLoad]:
    return WeatherHistoryLoad.objects.filter(status__in=OPEN_WEATHER_HISTORY_STATUSES)


def _quiet_for_planning(now: datetime) -> bool:
    return not update_windows(now, LEASE) and not live_priority(now)


def _fresh_time(now: datetime) -> datetime:
    return max(now, timezone.now())


def _cancel_invalid(load_id: int, scope: _PlantIdentity, now: datetime) -> None:
    with transaction.atomic():
        plant = lock_history_plant(scope.tenant_id, scope.region_id, scope.plant_id)
        if plant is None:
            return
        load = _open_loads().select_for_update().filter(pk=load_id, plant=plant).first()
        now = _fresh_time(now)
        if (
            load is not None
            and delivery_scope(load, plant, now, read_manual_days=_planner.manual_days) is None
        ):
            cancel_load(load, now)


def reconcile_weather_history(now: datetime) -> None:
    open_loads = (
        _open_loads()
        .order_by("plant_id")
        .values_list("pk", "plant_id", "plant__region_id", "plant__region__tenant_id")
    )
    failures = 0
    try:
        isolate(
            list(open_loads),
            lambda row: _cancel_invalid(row[0], _PlantIdentity(*row[1:]), now),
            logger=logger,
            event="weather_history_cancel_failed",
            name=lambda row: str(row[0]),
            back_off=lambda _: None,
        )
    except ItemsFailedError as error:
        failures = error.count
    now = _fresh_time(now)
    if _quiet_for_planning(now) and (candidate := _planner.candidate(now)) is not None:
        try:
            isolate(
                (candidate,),
                lambda item: _planner.reconcile(item, now),
                logger=logger,
                event="weather_history_plan_failed",
                name=lambda item: str(item.plant_id),
                back_off=lambda item: _planner.failures.defer(item.plant_id, now),
            )
        except ItemsFailedError as error:
            failures += error.count
    if failures:
        raise ItemsFailedError(failures)
