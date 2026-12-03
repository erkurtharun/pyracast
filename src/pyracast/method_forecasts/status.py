import time
from collections.abc import Iterator, Sequence
from dataclasses import asdict
from datetime import date, datetime

from django.core.management.base import CommandError
from django.db.models import OuterRef, QuerySet, Subquery

from pyracast.openmeteo.access import Mode
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantMethodFacts,
)

from .inputs import WeatherSite, plant_facts_from_recorded_site, prepare
from .models import MethodCheck, MethodSlotJob, RetrospectiveUnit, SlotStatus, UnitStatus
from .retrospective import Slot, issue_keys, latest_facts
from .retrospective_runtime import compute_retrospective


def issued_arrival_rows(
    plant: Plant, references: Sequence[datetime]
) -> list[tuple[datetime, date, dict[str, dict[str, object]] | None, list[str] | None]]:
    return list(
        MethodIssue.objects.filter(
            plant=plant,
            reference_at__in=references,
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
        )
        .order_by("reference_at", "target_date", "slot_at")
        .values_list("reference_at", "target_date", "inputs__target_runs", "diagnostics__members")
    )


def regions_with_weather_key_refusal(since: datetime) -> QuerySet[MethodIssue, int]:
    live = MethodIssue.objects.filter(origin=MethodIssueOrigin.LIVE)
    latest_reference = (
        live.filter(plant_id=OuterRef("plant_id"))
        .order_by("-reference_at")
        .values("reference_at")[:1]
    )
    issue_refusals = live.filter(
        reference_at=Subquery(latest_reference),
        issued_at__gte=since,
        inputs__provider_outcomes__access="provider_access_denied",
    ).values_list("plant__region_id", flat=True)
    jobs = MethodSlotJob.objects.filter(status__in=(SlotStatus.SUCCEEDED, SlotStatus.FAILED))
    latest_job = (
        jobs.filter(plant_id=OuterRef("plant_id")).order_by("-slot_at").values("slot_at")[:1]
    )
    job_refusals = jobs.filter(
        slot_at=Subquery(latest_job),
        key_refused=True,
        finished_at__gte=since,
    ).values_list("plant__region_id", flat=True)
    return issue_refusals.union(job_refusals)


def _issue(row: MethodIssue) -> dict[str, object]:
    return {
        "version": row.version,
        "target_date": row.target_date,
        "slot_at": row.slot_at,
        "issued_at": row.issued_at,
        "status": row.status,
        "mode": row.mode,
        "origin": row.origin,
        "members": row.diagnostics.get("members", []),
        "runs": row.inputs.get("target_runs", {}),
        "energy_mwh": row.payloads["60"]["energy_mwh"] if row.payloads is not None else None,
        "compute_seconds": row.diagnostics.get("compute_seconds"),
    }


def status(plant: Plant, limit: int) -> dict[str, object]:
    latest = PlantMethodFacts.objects.filter(plant=plant).order_by("-revision").first()
    jobs = list(
        MethodSlotJob.objects.filter(plant=plant)
        .order_by("-slot_at")[:limit]
        .values("id", "slot_at", "phase", "status", "attempts", "last_error")
    )
    issues: dict[datetime, list[dict[str, object]]] = {}
    for row in MethodIssue.objects.filter(
        plant=plant,
        origin=MethodIssueOrigin.LIVE,
        reference_at__in=[job["slot_at"] for job in jobs],
    ).order_by("slot_at", "version", "target_date"):
        issues.setdefault(row.reference_at, []).append(_issue(row))
    checks: dict[int, list[dict[str, object]]] = {}
    for check in (
        MethodCheck.objects.filter(job_id__in=[job["id"] for job in jobs])
        .order_by("check_at")
        .values(
            "job_id",
            "check_at",
            "started_at",
            "finished_at",
            "runs",
            "issued",
            "late_days",
            "meter_day_complete",
        )
    ):
        checks.setdefault(check["job_id"], []).append(
            {key: value for key, value in check.items() if key != "job_id"}
        )
    return {
        "facts_revision": latest.revision if latest is not None else None,
        "slots": [
            {
                **job,
                "issues": issues.get(job["slot_at"], []),
                "checks": checks.get(job["id"], []),
            }
            for job in jobs
        ],
    }


def export_inputs(
    plant: Plant, slot: datetime, *, origin: MethodIssueOrigin = MethodIssueOrigin.LIVE
) -> dict[str, object]:
    rows = (
        MethodIssue.objects.filter(
            plant=plant, slot_at=slot, origin=origin, inputs__has_key="as_of"
        )
        .select_related("facts")
        .order_by("target_date", "version")
    )
    groups: dict[tuple[str, ...], list[MethodIssue]] = {}
    for row in rows:
        groups.setdefault(tuple(row.inputs.get("target_days", ())), []).append(row)
    if not groups:
        raise CommandError("No replayable inputs were recorded for this slot.", returncode=2)
    calls = [_replay(group) for group in groups.values()]
    return {"digests_equal": all(call["digests_equal"] for call in calls), "calls": calls}


def _replay(rows: Sequence[MethodIssue]) -> dict[str, object]:
    row = rows[0]
    stored = row.inputs
    facts = plant_facts_from_recorded_site(stored["site"], row.facts)
    replay = prepare(
        WeatherSite(facts, row.facts, row.reference_at, Mode(row.mode)),
        datetime.fromisoformat(stored["as_of"]),
        {},
        snapshot_ids=stored["meter_snapshot_ids"],
        weather_ids=stored["weather_ids"],
        target_days=(
            tuple(date.fromisoformat(day) for day in stored["target_days"])
            if "target_days" in stored
            else None
        ),
        meter_known_by=(
            datetime.fromisoformat(stored["meter_known_by"]) if "meter_known_by" in stored else None
        ),
    )
    return {
        "target_days": replay.inputs.target_days,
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


def _line(
    slot: Slot,
    row: MethodIssue | None,
    status: str | None,
    inputs: object,
    digests_equal: object = None,
) -> dict[str, object]:
    return {
        "target_date": slot.target_date,
        "slot_at": slot.slot_at,
        "status": row.status if row is not None else status,
        "inputs": inputs,
        "recorded": row.inputs if row is not None else None,
        "steps": row.steps if row is not None else None,
        "diagnostics": row.diagnostics if row is not None else None,
        "digests_equal": digests_equal,
    }


def _stored_lines(plant: Plant, slots: Sequence[Slot]) -> Iterator[dict[str, object]]:
    updates = [slot.slot_at for slot in slots]
    rows = {
        Slot(row.target_date, row.slot_at): row
        for row in issue_keys(plant)
        .filter(origin=MethodIssueOrigin.RETROSPECTIVE, slot_at__in=updates)
        .select_related("facts")
    }
    reasons: dict[Slot, str | None] = {}
    for day, update, reason in (
        RetrospectiveUnit.objects.filter(
            request__plant=plant, status=UnitStatus.DONE, slot_at__in=updates
        )
        .order_by("-finished_at", "-pk")
        .values_list("target_date", "slot_at", "reason")
    ):
        reasons.setdefault(Slot(day, update), reason or None)
    for slot in slots:
        row = rows.get(slot)
        if row is None:
            yield _line(slot, None, reasons.get(slot), None)
        else:
            row.facts.plant = plant
            replay = _replay((row,))
            yield _line(slot, row, None, replay["inputs"], replay["digests_equal"])


def retrospective_lines(
    plant: Plant, slots: Sequence[Slot], *, stored: bool, now: datetime
) -> Iterator[dict[str, object]]:
    if stored:
        yield from _stored_lines(plant, slots)
        return
    facts = latest_facts(plant)
    if facts is None:
        raise CommandError("The plant has no method facts.", returncode=2)
    for slot in slots:
        yield _trial_line(plant, facts, slot, now)


def _trial_line(
    plant: Plant, facts: PlantMethodFacts, slot: Slot, now: datetime
) -> dict[str, object]:
    started = time.monotonic()
    result = compute_retrospective(
        plant, facts, slot.slot_at, now, lambda: time.monotonic() - started
    )
    row = next(iter(result.rows), None)
    inputs = asdict(result.inputs) if result.inputs is not None else None
    return _line(slot, row, result.reason, inputs)
