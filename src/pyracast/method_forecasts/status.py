from dataclasses import asdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.core.management.base import CommandError
from django.utils import timezone

from pyracast.forecast_method.contract import PlantFacts, Site
from pyracast.openmeteo.access import Mode
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    Plant,
    PlantMethodFacts,
    PublishedSeries,
)
from pyracast.plants.published_series import published_series_by_day

from .inputs import WeatherSite, dated_facts, prepare
from .models import MethodSlotJob


def _issue(row: MethodIssue) -> dict[str, object]:
    return {
        "version": row.version,
        "target_date": row.target_date,
        "issued_at": row.issued_at,
        "status": row.status,
        "mode": row.mode,
        "origin": row.origin,
        "members": row.diagnostics.get("members", []),
        "runs": row.inputs.get("target_runs", {}),
        "energy_mwh": row.payloads["60"]["energy_mwh"] if row.payloads is not None else None,
        "compute_seconds": row.diagnostics.get("compute_seconds"),
    }


def publication_record(row: PublishedSeries) -> dict[str, object]:
    return {
        "id": row.pk,
        "plant_id": row.plant_id,
        "series": row.series,
        "first_day": row.first_day,
        "recorded_at": row.recorded_at,
        "actor_id": row.actor_id,
        "reason": row.reason,
    }


def status(plant: Plant, limit: int) -> dict[str, object]:
    latest = PlantMethodFacts.objects.filter(plant=plant).order_by("-revision").first()
    jobs = list(
        MethodSlotJob.objects.filter(plant=plant)
        .order_by("-slot_at")[:limit]
        .values("slot_at", "status", "attempts", "last_error")
    )
    issues: dict[datetime, list[dict[str, object]]] = {}
    for row in MethodIssue.objects.filter(
        plant=plant, origin=MethodIssueOrigin.LIVE, slot_at__in=[job["slot_at"] for job in jobs]
    ).order_by("version", "target_date"):
        issues.setdefault(row.slot_at, []).append(_issue(row))
    today = timezone.now().astimezone(ZoneInfo(plant.region.timezone)).date()
    series = published_series_by_day(plant.pk, today, today + timedelta(days=2))
    return {
        "facts_revision": latest.revision if latest is not None else None,
        "slots": [{**job, "issues": issues.get(job["slot_at"], [])} for job in jobs],
        "published_series": {day.isoformat(): value for day, value in series.items()},
        "publication_history": [
            publication_record(row)
            for row in PublishedSeries.objects.filter(plant=plant).order_by("-recorded_at", "-pk")
        ],
    }


def export_inputs(plant: Plant, slot: datetime) -> dict[str, object]:
    rows = list(
        MethodIssue.objects.filter(plant=plant, slot_at=slot, inputs__has_key="as_of")
        .select_related("facts")
        .order_by("version", "target_date")
    )
    if not rows:
        raise CommandError("No replayable inputs were recorded for this slot.", returncode=2)
    row = rows[0]
    stored = row.inputs
    site = stored["site"]
    facts = PlantFacts(
        Site(site["latitude"], site["longitude"], row.facts.altitude_m),
        site["timezone"],
        dated_facts(row.facts),
    )
    replay = prepare(
        WeatherSite(facts, row.facts, row.slot_at, Mode(row.mode)),
        datetime.fromisoformat(stored["as_of"]),
        {},
        snapshot_ids=stored["meter_snapshot_ids"],
        weather_ids=stored["weather_ids"],
    )
    return {
        "inputs": asdict(replay.inputs),
        "digests_equal": all(
            all(
                replay.manifest[key] == row.inputs[key]
                for key in ("history_sha256", "meter_sha256")
            )
            and replay.target_runs[row.target_date.isoformat()] == row.inputs["target_runs"]
            for row in rows
        ),
    }
