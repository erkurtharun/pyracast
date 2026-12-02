from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal, TypedDict, cast

from django.db.models import QuerySet

from pyracast.forecast_method.contract import (
    DatedFacts,
    Member,
    MeterHour,
    MethodInput,
    PlantFacts,
    Site,
    WeatherHour,
)
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.points import coordinate_decimal, rounded_point
from pyracast.irradiance import local_day_bounds
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import Point
from pyracast.plants.measurements import select_plant_meter
from pyracast.plants.models import PlantMethodFacts

from .assemble import (
    StoredWeather,
    assemble,
    history_digest,
    horizons,
    meter_digest,
    slot_day,
)
from .gate import HOUR, cycle_at, history_candidates


@dataclass(frozen=True)
class WeatherSite:
    plant: PlantFacts
    facts: PlantMethodFacts
    slot: datetime
    mode: Mode

    @property
    def point(self) -> Point:
        return rounded_point(self.plant.site.latitude, self.plant.site.longitude)


@dataclass(frozen=True)
class Prepared:
    inputs: MethodInput
    manifest: dict[str, object]
    target_runs: dict[str, dict[str, dict[str, object]]]
    elevations: dict[str, dict[str, float]]
    dropped_meter: int


def dated_facts(row: PlantMethodFacts) -> tuple[DatedFacts, ...]:
    return tuple(
        DatedFacts(
            datetime.fromisoformat(item["first_day"]).date(), item["dc_mw"], item["export_limit_mw"]
        )
        for item in row.facts
    )


class RecordedSite(TypedDict):
    latitude: float
    longitude: float
    timezone: str


def plant_facts_from_recorded_site(site: RecordedSite, facts: PlantMethodFacts) -> PlantFacts:
    return PlantFacts(
        Site(site["latitude"], site["longitude"], facts.altitude_m),
        site["timezone"],
        dated_facts(facts),
    )


def read_weather(row: HostedRun) -> StoredWeather:
    return StoredWeather(
        row.pk,
        Member(row.model),
        cast(Literal["single_run", "fixed_24h"], row.kind),
        row.run_time,
        tuple(
            WeatherHour(row.first_hour + index * HOUR, ghi, dni, dhi, temperature, wind)
            for index, (ghi, dni, dhi, temperature, wind) in enumerate(
                zip(row.ghi, row.dni, row.dhi, row.temperature_2m, row.wind_speed_10m, strict=True)
            )
        ),
        row.fetched_at,
        row.sha256,
        row.elevation_m,
        row.version,
    )


def held_weather(point: Point, mode: Mode) -> QuerySet[HostedRun]:
    return HostedRun.objects.filter(
        latitude=coordinate_decimal(point.latitude),
        longitude=coordinate_decimal(point.longitude),
        mode=mode,
    )


def _weather(
    site: WeatherSite, as_of: datetime, weather_ids: list[int] | None
) -> Iterable[StoredWeather]:
    first = site.facts.history_from
    start, _ = local_day_bounds(first, site.plant.timezone)
    days = horizons(site.slot, site.plant.timezone)
    oldest = min(
        cycle_at(start.date(), 0),
        *(
            run
            for member in Member
            for run in history_candidates(member, site.slot, first, days[0])
        ),
    )
    rows = (
        held_weather(site.point, site.mode)
        .filter(
            kind__in=("single_run", "fixed_24h"),
            fetched_at__lte=as_of,
            first_hour__gte=oldest,
            first_hour__lte=site.slot,
        )
        .defer("request", "cell_latitude", "cell_longitude")
    )
    if weather_ids is not None:
        rows = rows.filter(pk__in=weather_ids)
    else:
        run_key = ("model", "kind", "first_hour")
        rows = rows.order_by(*run_key, "-version").distinct(*run_key)
    return map(read_weather, rows.iterator(chunk_size=100))


def prepare(
    site: WeatherSite,
    as_of: datetime,
    errors: dict[str, str],
    *,
    snapshot_ids: list[int] | None = None,
    weather_ids: list[int] | None = None,
    target_days: tuple[date, ...] | None = None,
    meter_known_by: datetime | None = None,
) -> Prepared:
    plant, slot = site.plant, site.slot
    first = site.facts.history_from
    start, _ = local_day_bounds(first, plant.timezone)
    meter_start, meter_end = local_day_bounds(slot_day(slot, plant.timezone), plant.timezone)
    rows, dropped = select_plant_meter(
        site.facts.plant,
        start,
        meter_end if meter_known_by is None else meter_start,
        slot if meter_known_by is None else meter_known_by,
        snapshot_ids=snapshot_ids,
    )
    meter = tuple(MeterHour(row.starts_at, row.energy_mwh) for row in rows)
    weather = tuple(_weather(site, as_of, weather_ids))
    inputs = assemble(plant, slot, first, weather, meter, as_of=as_of, target_days=target_days)
    runs: dict[str, dict[str, dict[str, object]]] = {
        day.isoformat(): {} for day in inputs.target_days
    }
    elevations: dict[str, dict[str, float]] = {day.isoformat(): {} for day in inputs.target_days}
    by_run: dict[tuple[Member, datetime | None], StoredWeather] = {
        (row.member, row.initialised_at): row for row in weather if row.initialised_at is not None
    }
    for run in inputs.runs:
        row = by_run[run.member, run.initialised_at]
        name, day = run.member.value, run.day.isoformat()
        runs[day][name] = {
            "id": row.id,
            "sha256": row.sha256,
            "kind": row.kind,
            "initialised_at": row.hours[0].start.isoformat(),
        }
        elevations[day][name] = row.elevation_m
    location: Site = plant.site
    manifest: dict[str, object] = {
        "as_of": as_of.isoformat(),
        "site": {
            "latitude": location.latitude,
            "longitude": location.longitude,
            "timezone": plant.timezone,
        },
        "history_sha256": history_digest(inputs.history),
        "weather_ids": sorted(row.id for row in weather),
        "meter_sha256": meter_digest(inputs.meter),
        "meter_snapshot_ids": sorted({row.snapshot.pk for row in rows if row.snapshot is not None}),
        "provider_outcomes": errors,
    }
    if target_days is not None:
        manifest["target_days"] = [day.isoformat() for day in target_days]
    if meter_known_by is not None:
        manifest["meter_known_by"] = meter_known_by.isoformat()
    return Prepared(inputs, manifest, runs, elevations, dropped)
