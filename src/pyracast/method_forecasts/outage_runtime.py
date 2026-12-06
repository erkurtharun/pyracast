import logging
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import NotRequired, TypedDict, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q, QuerySet
from django.utils import timezone
from dramatiq import Actor

from pyracast.accounts.authorization import require_platform_admin
from pyracast.background.deadlines import DISPATCH_RESERVATION, LEASE
from pyracast.background.failures import log_failure, queue_full
from pyracast.incidents.candidates import sync_signals
from pyracast.incidents.detection_state import (
    DetectionDataStatus,
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
    current_outage_meter_revisions,
)
from pyracast.incidents.models import OutageCandidate, OutageCandidateKind, OutageReviewStatus
from pyracast.incidents.rescan import flag_signals_for_rescan
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.outage_reference_benchmark import ReferenceBenchmark, scope_digest
from pyracast.method_forecasts.outage_sources import (
    ReferenceHours,
    comparable_day,
    measured_hours,
    satellite_request,
    solcast_hours,
)
from pyracast.method_forecasts.retrospective_throttle import update_windows
from pyracast.openmeteo.access import configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.satellite import (
    SATELLITE_MODEL,
    SATELLITE_SOURCE,
    SatelliteSeries,
    fetch_satellite,
)
from pyracast.plants.capacity import (
    Row,
    capacity_rows,
    covering,
    current_capacity,
    in_force,
    latest_capacity,
)
from pyracast.plants.forecasting import power_limit
from pyracast.plants.measurements import select_measurements
from pyracast.plants.models import Plant, PlantConfiguration, active_plant
from pyracast.plants.outage_signals import (
    DetectionCheckpoint,
    DetectionHour,
    OutageSignal,
    SignalStatus,
    advance_derating,
    continue_stop,
    daily_comparison,
    initial_checkpoint,
    open_derating,
    recover_stop,
    short_stops,
)
from pyracast.plants.transfer import transfer_model
from pyracast.regions.models import Region, approved_at_current_revision

logger = logging.getLogger(__name__)
DAY = timedelta(days=1)
MAX_BATCH_DAYS = 11
MAX_HISTORY = timedelta(days=400)
RECENT_RETRY_DAYS = timedelta(days=3)
RECHECK = timedelta(hours=2)
CATCHUP = DISPATCH_RESERVATION + timedelta(seconds=30)
DISPATCH_LIMIT = 12


class StoredCheckpoint(TypedDict):
    detector: DetectionCheckpoint
    meter_identity: int | None
    generation: NotRequired[str | None]
    requested_by_id: NotRequired[int | None]
    recheck_until: NotRequired[str | None]


@dataclass(frozen=True, slots=True)
class ScanClaim:
    scan_id: int
    configuration: PlantConfiguration
    capacity_id: int
    capacity_rows: tuple[Row, ...]
    lease_end: datetime
    generation: str | None
    requested_by_id: int | None
    recheck_until: date | None
    start_day: date
    end_day: date
    today: date
    measured_identity: int | None
    previous: date | None
    last_usable_at: datetime | None
    state: DetectionCheckpoint
    reference_source: OutageReferenceSource | None


@dataclass(frozen=True, slots=True)
class ScanResult:
    signals: list[OutageSignal]
    processed_through: date | None
    last_usable_at: datetime | None
    state: DetectionCheckpoint
    status: DetectionDataStatus
    evaluated_bounds: tuple[datetime, datetime] | None


def _eligible_plants() -> QuerySet[Plant]:
    return Plant.objects.active().filter(
        approved_at_current_revision("region__"),
        current_configuration__region_revision=F("region__approved_revision"),
    )


def dispatch_outage_detection(actor: Actor[[int], None], *, now: datetime) -> int:
    if update_windows(now, LEASE) or queue_full(actor, logger):
        return 0
    new = (
        _eligible_plants()
        .filter(outagedetectionscan__isnull=True)
        .order_by("pk")
        .values_list("pk", "current_configuration_id")[:DISPATCH_LIMIT]
    )
    OutageDetectionScan.objects.bulk_create(
        [
            OutageDetectionScan(
                plant_id=plant_id,
                configuration_id=configuration_id,
                next_scan_at=now,
                data_status=DetectionDataStatus.REFERENCE_UNVERIFIED,
            )
            for plant_id, configuration_id in new
        ],
        ignore_conflicts=True,
    )
    due = OutageDetectionScan.objects.filter(
        active_plant("plant__"),
        approved_at_current_revision("plant__region__"),
        plant__current_configuration__region_revision=F("plant__region__approved_revision"),
        next_scan_at__lte=now,
    ).filter(Q(claimed_until__isnull=True) | Q(claimed_until__lte=now))
    with transaction.atomic():
        reserved = list(
            due.select_for_update(of=("self",), skip_locked=True)
            .order_by("next_scan_at", "pk")
            .values_list("pk", flat=True)[:DISPATCH_LIMIT]
        )
        OutageDetectionScan.objects.filter(pk__in=reserved).update(
            next_scan_at=now + DISPATCH_RESERVATION
        )
    for pk in reserved:
        actor.send(pk)
    return len(reserved)


def _meter_identity(configuration: PlantConfiguration) -> tuple[int | None, datetime | None]:
    meter = current_outage_meter_revisions(configuration).only("revision", "connected_at").first()
    if meter is None:
        return None, None
    # A plant's first verified meter can supply authorized historical readings.
    return meter.pk, meter.connected_at if meter.revision > 1 else None


def _first_full_meter_day(meter_starts_at: datetime, zone: ZoneInfo) -> date:
    day = meter_starts_at.astimezone(zone).date()
    start, _ = local_day_bounds(day, zone.key)
    return day + DAY if meter_starts_at > start else day


def _historical_limit(
    configuration: PlantConfiguration,
    today: date,
    meter_starts_at: datetime | None = None,
    *,
    rows: tuple[Row, ...] | None = None,
) -> date:
    if rows is None:
        capacity = latest_capacity(configuration.plant_id)
        rows = capacity_rows(capacity) if capacity is not None else ()
    first = max(today - MAX_HISTORY, rows[0].first_day) if rows else today
    binding = configuration.binding
    if binding is not None and binding.installation_date is not None:
        first = max(first, binding.installation_date)
    zone = ZoneInfo(configuration.timezone)
    if configuration.revision > 1:
        first = max(first, configuration.created_at.astimezone(zone).date())
    if meter_starts_at is not None:
        first = max(first, _first_full_meter_day(meter_starts_at, zone))
    return first


def _decision(configuration_id: int, identity: int | None) -> OutageReferenceDecision | None:
    return (
        OutageReferenceDecision.objects.filter(
            configuration_id=configuration_id, meter_identity_id=identity
        )
        .order_by("-pk")
        .first()
    )


@transaction.atomic
def record_outage_reference(
    plant_id: int,
    *,
    configuration_id: int,
    meter_identity_id: int | None,
    benchmark: ReferenceBenchmark,
    now: datetime,
) -> OutageReferenceDecision:
    source, evidence = benchmark.selection(now)
    region_id = Plant.objects.values_list("region_id", flat=True).get(pk=plant_id)
    Region.objects.select_for_update().filter(pk=region_id).first()
    plant = _eligible_plants().select_for_update(of=("self",)).get(pk=plant_id)
    configuration = cast(PlantConfiguration, plant.current_configuration)
    identity, meter_starts_at = _meter_identity(configuration)
    if configuration.pk != configuration_id or identity != meter_identity_id:
        raise ValidationError(
            "The outage benchmark no longer matches the plant configuration or meter."
        )
    if benchmark.scope_sha256 != scope_digest(plant.pk, configuration.pk, identity):
        raise ValidationError(
            "The outage benchmark report belongs to a different measurement scope."
        )
    if meter_starts_at is not None:
        zone = ZoneInfo(configuration.timezone)
        first_day = _first_full_meter_day(meter_starts_at, zone)
        first_hour, _ = local_day_bounds(first_day, zone.key)
        if benchmark.holdout_start < first_hour:
            raise ValidationError(
                "The holdout begins before the replacement meter's first full day."
            )
        if benchmark.fit_through < first_hour:
            raise ValidationError("The fit ends before the replacement meter's first full day.")
    current = _decision(configuration_id, identity)
    if current is not None and current.source == source and current.evidence == evidence:
        return current
    if OutageReferenceDecision.objects.filter(
        configuration_id=configuration_id,
        meter_identity_id=identity,
        evidence__benchmark_id=benchmark.identifier,
    ).exists():
        raise ValidationError("An outage benchmark identifier cannot replace a recorded decision.")
    decision = OutageReferenceDecision.objects.create(
        configuration=configuration, meter_identity_id=identity, source=source, evidence=evidence
    )
    scan, _ = OutageDetectionScan.objects.select_for_update().get_or_create(
        plant=plant, defaults={"configuration": configuration, "next_scan_at": now}
    )
    checkpoint = cast(StoredCheckpoint, scan.checkpoint)
    scope_matches = (
        scan.configuration_id == configuration_id and checkpoint.get("meter_identity") == identity
    )
    state = (
        checkpoint.get("detector", initial_checkpoint()) if scope_matches else initial_checkpoint()
    )
    if current is not None and current.source == source and state["reference_source"] == source:
        return decision
    if (
        not scope_matches
        or state["reference_source"] != source
        or (current is None and meter_starts_at is not None)
    ):
        zone_name = configuration.timezone
        zone = ZoneInfo(zone_name)
        today = now.astimezone(zone).date()
        rewind = _historical_limit(configuration, today, meter_starts_at)
        flag_signals_for_rescan(
            plant_id,
            configuration_id=configuration_id,
            from_at=local_day_bounds(rewind, zone_name)[0],
            requested_at=now,
            other_than=source,
        )
        state = {**initial_checkpoint(), "reference_source": source}
        scan.configuration = configuration
        scan.processed_through = rewind - DAY if rewind <= today else None
        scan.last_usable_at = None
        scan.evaluated_at = None
        scan.checkpoint = StoredCheckpoint(
            detector=state, meter_identity=identity, recheck_until=(today - DAY).isoformat()
        )
    scan.checkpoint = {**scan.checkpoint, "generation": uuid4().hex}
    scan.next_scan_at = now
    scan.claimed_until = None
    scan.data_status = DetectionDataStatus.PENDING
    scan.save()
    return decision


@transaction.atomic
def request_outage_rescan(actor: User, plant_id: int, *, from_day: date, now: datetime) -> date:
    require_platform_admin(actor)
    plant = _eligible_plants().select_for_update(of=("self",)).get(pk=plant_id)
    configuration = cast(PlantConfiguration, plant.current_configuration)
    zone = ZoneInfo(configuration.timezone)
    today = now.astimezone(zone).date()
    identity, meter_starts_at = _meter_identity(configuration)
    earliest = _historical_limit(configuration, today, meter_starts_at)
    if not earliest <= from_day < today:
        raise ValidationError(f"Choose a completed local day from {earliest} up to {today - DAY}.")
    scan, _ = OutageDetectionScan.objects.select_for_update().get_or_create(
        plant=plant, defaults={"configuration": configuration, "next_scan_at": now}
    )
    return _rewind_scan(
        scan, configuration, identity, earliest, from_day, today - DAY, now, actor.pk
    )


def recheck_capacity_history(plant: Plant, first_day: date, now: datetime) -> None:
    scan = OutageDetectionScan.objects.select_for_update().filter(plant=plant).first()
    configuration = plant.current_configuration
    if (
        scan is None
        or configuration is None
        or scan.configuration_id != configuration.pk
        or scan.processed_through is None
        or first_day > scan.processed_through
    ):
        return
    today = now.astimezone(ZoneInfo(configuration.timezone)).date()
    earliest = _historical_limit(configuration, today, _meter_identity(configuration)[1])
    flag_signals_for_rescan(
        plant.pk,
        configuration_id=configuration.pk,
        from_at=local_day_bounds(first_day, configuration.timezone)[0],
        requested_at=now,
        replaces_support=True,
    )
    checkpoint = cast(StoredCheckpoint, scan.checkpoint)
    detector = checkpoint.get("detector", initial_checkpoint())
    fresh: DetectionCheckpoint = {
        **initial_checkpoint(),
        "reference_source": detector["reference_source"],
    }
    if scan.processed_through < earliest and detector == fresh:
        return
    through = scan.processed_through
    if (previous_end := checkpoint.get("recheck_until")) is not None:
        through = max(through, date.fromisoformat(previous_end))
    # Any kept window or factor could rest on a changed or uncovered day: rebuild like a fresh scan.
    # The scan keeps its meter scope; a claim under another meter starts from scratch anyway.
    _restart_scan(
        scan, configuration, checkpoint.get("meter_identity"), fresh, earliest, through, now, None
    )


def _rewind_scan(
    scan: OutageDetectionScan,
    configuration: PlantConfiguration,
    identity: int | None,
    earliest: date,
    from_day: date,
    through: date,
    now: datetime,
    actor_id: int | None,
) -> date:
    zone = ZoneInfo(configuration.timezone)
    previous = cast(StoredCheckpoint, scan.checkpoint)
    state = initial_checkpoint()
    rewind = from_day
    if scan.configuration_id == configuration.pk and previous.get("meter_identity") == identity:
        prior = previous.get("detector", initial_checkpoint())
        state["reference_source"] = prior["reference_source"]
        active = prior["active"]
        if active is not None:
            rewind = max(
                earliest,
                min(rewind, datetime.fromisoformat(active["start"]).astimezone(zone).date()),
            )
        baseline = prior["baseline"]
        if baseline is not None:
            if date.fromisoformat(baseline["windows"][-1]["day"]) < rewind:
                state["baseline"] = baseline
                state["healthy_through"] = baseline["windows"][-1]["ends"]
            else:
                rewind = max(
                    earliest, min(rewind, date.fromisoformat(baseline["windows"][0]["day"]))
                )
    flag_signals_for_rescan(
        scan.plant_id,
        configuration_id=configuration.pk,
        from_at=local_day_bounds(rewind, configuration.timezone)[0],
        requested_at=now,
    )
    _restart_scan(scan, configuration, identity, state, rewind, through, now, actor_id)
    return rewind


def _restart_scan(
    scan: OutageDetectionScan,
    configuration: PlantConfiguration,
    identity: int | None,
    state: DetectionCheckpoint,
    first_day: date,
    through: date,
    now: datetime,
    actor_id: int | None,
) -> None:
    scan.configuration = configuration
    scan.next_scan_at = now
    scan.claimed_until = None
    scan.processed_through = first_day - DAY
    scan.last_usable_at = None
    scan.data_status = DetectionDataStatus.PENDING
    scan.checkpoint = StoredCheckpoint(
        detector=state,
        meter_identity=identity,
        generation=uuid4().hex,
        requested_by_id=actor_id,
        recheck_until=through.isoformat(),
    )
    scan.save()


@transaction.atomic
def _claim(scan_id: int, now: datetime) -> ScanClaim | None:
    plant_id = (
        OutageDetectionScan.objects.filter(pk=scan_id).values_list("plant_id", flat=True).first()
    )
    if plant_id is None:
        return None
    plant = (
        _eligible_plants()
        .select_for_update(of=("self",))
        .filter(pk=plant_id)
        .select_related("current_configuration")
        .first()
    )
    if plant is None or (configuration := plant.current_configuration) is None:
        return None
    scan = OutageDetectionScan.objects.select_for_update().get(pk=scan_id, plant=plant)
    if (
        scan.claimed_until is not None and scan.claimed_until > now
    ) or scan.next_scan_at > now + DISPATCH_RESERVATION:
        return None
    zone = ZoneInfo(configuration.timezone)
    today = now.astimezone(zone).date()
    identity, meter_starts_at = _meter_identity(configuration)
    checkpoint = cast(StoredCheckpoint, scan.checkpoint)
    same_scope = (
        configuration.pk == scan.configuration_id and checkpoint.get("meter_identity") == identity
    )
    decision = _decision(configuration.pk, identity)
    source = None if decision is None else OutageReferenceSource(decision.source)
    previous = scan.processed_through if same_scope else None
    usable = scan.last_usable_at if same_scope else None
    state = checkpoint.get("detector", initial_checkpoint()) if same_scope else initial_checkpoint()
    if source is not None and state["reference_source"] != source:
        state = {**initial_checkpoint(), "reference_source": source}
        previous = None
        usable = None
    capacity = current_capacity(plant.pk)
    rows = capacity_rows(capacity)
    first = _historical_limit(configuration, today, meter_starts_at, rows=rows)
    if previous is not None:
        first = max(first, previous + DAY)
    last = min(today - DAY, first + (MAX_BATCH_DAYS - 1) * DAY)
    lease_end = now + LEASE
    recheck_until = checkpoint.get("recheck_until")
    scan.claimed_until = lease_end
    scan.save(update_fields=("claimed_until",))
    return ScanClaim(
        scan.pk,
        configuration,
        capacity.pk,
        rows,
        lease_end,
        checkpoint.get("generation"),
        checkpoint.get("requested_by_id"),
        date.fromisoformat(recheck_until) if recheck_until is not None else None,
        first,
        last,
        today,
        identity,
        previous,
        usable,
        state,
        source,
    )


def _satellite(claim: ScanClaim, start: datetime, end: datetime) -> SatelliteSeries | None:
    request = satellite_request(claim.configuration, start, end)
    if request is None:
        return None
    try:
        return fetch_satellite(request, configured_access(), now=timezone.now)
    except OpenMeteoError as error:
        log_failure(
            logger,
            "outage_satellite_source_unavailable",
            error,
            plant=claim.configuration.plant_id,
            code=error.code,
        )
        return None


def _source_status(hours: tuple[DetectionHour, ...]) -> DetectionDataStatus:
    if not hours:
        return DetectionDataStatus.INSUFFICIENT_SUPPORT
    if not any(hour.valid_actual is not None for hour in hours):
        return DetectionDataStatus.MISSING_PRODUCTION
    if not all(hour.reference for hour in hours):
        return DetectionDataStatus.MISSING_REFERENCE
    if not all(hour.valid_actual is not None for hour in hours):
        return DetectionDataStatus.MISSING_PRODUCTION
    return DetectionDataStatus.INSUFFICIENT_SUPPORT


def _day_iterator(start: date, end: date) -> Iterable[date]:
    return (start + offset * DAY for offset in range((end - start).days + 1))


def _collect(
    claim: ScanClaim, source: OutageReferenceSource, start: datetime, end: datetime, now: datetime
) -> ReferenceHours:
    if source == OutageReferenceSource.SOLCAST:
        return ReferenceHours(
            solcast_hours(claim.configuration, start, end, now, claim.capacity_rows), None
        )
    return ReferenceHours({}, _satellite(claim, start, end))


def _reference_model(claim: ScanClaim) -> str:
    if claim.reference_source == OutageReferenceSource.SATELLITE:
        return SATELLITE_MODEL
    return transfer_model(claim.configuration, None)


def _attach_scope(
    signal: OutageSignal,
    claim: ScanClaim,
    references: ReferenceHours,
    authoritative: dict[str, list[list[str]]],
) -> OutageSignal:
    configuration = claim.configuration
    source = signal.evidence.get("reference_source")
    evidence = {
        **signal.evidence,
        "configuration_id": configuration.pk,
        "measurement_basis": configuration.measurement_basis,
        "reference_model": _reference_model(claim),
        "meter_identity_revision_id": claim.measured_identity,
    }
    if isinstance(source, str) and source in authoritative:
        evidence["authoritative_intervals"] = authoritative[source]
    if source == SATELLITE_SOURCE and references.satellite is not None:
        satellite = references.satellite
        evidence["satellite_grid"] = [satellite.latitude, satellite.longitude]
    return replace(signal, evidence=evidence)


def _open_short_stops(claim: ScanClaim) -> list[OutageSignal]:
    configuration = claim.configuration
    # Only stops on days this scan has passed; one awaiting a recheck is rebuilt from its days.
    rows = (
        OutageCandidate.objects.filter(
            plant_id=configuration.plant_id,
            kind=OutageCandidateKind.SHORT_STOP,
            review_status=OutageReviewStatus.PENDING,
            ends_at__isnull=True,
            observed_through__lte=local_day_bounds(claim.start_day, configuration.timezone)[0],
            evidence__configuration_id=configuration.pk,
            evidence__meter_identity_revision_id=claim.measured_identity,
            evidence__reference_source=claim.reference_source,
            evidence__reference_model=_reference_model(claim),
        )
        .exclude(evidence__has_key="recheck_requested_at")
        .order_by("-observed_through", "-pk")[:MAX_BATCH_DAYS]
    )
    return [
        OutageSignal(
            "short_stop",
            row.starts_at,
            None,
            row.observed_through,
            row.severity,
            row.actual_mwh,
            row.expected_mwh,
            cast(SignalStatus, row.status),
            row.evidence,
            row.algorithm_version,
        )
        for row in rows
    ]


def _track_authoritative(intervals: list[list[str]], hours: list[DetectionHour]) -> None:
    for hour in hours:
        start, end = hour.starts_at.isoformat(), hour.ends_at.isoformat()
        if intervals and intervals[-1][1] == start:
            intervals[-1][1] = end
        else:
            intervals.append([start, end])


def evaluate_claim(claim: ScanClaim, now: datetime) -> ScanResult:
    configuration = claim.configuration
    current = in_force(claim.capacity_rows, claim.today)
    cap = power_limit(configuration, current.export_limit_mw) if current is not None else None
    if cap is None or current is None:
        return ScanResult(
            [],
            claim.end_day,
            claim.last_usable_at,
            claim.state,
            DetectionDataStatus.UNSUPPORTED_CONFIGURATION,
            None,
        )
    source = claim.reference_source
    if source is None:
        return ScanResult(
            [],
            claim.previous,
            claim.last_usable_at,
            claim.state,
            DetectionDataStatus.REFERENCE_UNVERIFIED,
            None,
        )
    state = claim.state
    signals: list[OutageSignal] = []
    processed, usable = claim.previous, claim.last_usable_at
    status = DetectionDataStatus.PENDING
    bounds: tuple[datetime, datetime] | None = None
    references = ReferenceHours({}, None)
    authoritative: dict[str, list[list[str]]] = {}
    awaiting_recovery = _open_short_stops(claim)
    if claim.start_day <= claim.end_day:
        zone = configuration.timezone
        start = local_day_bounds(claim.start_day, zone)[0]
        end = local_day_bounds(claim.end_day, zone)[1]
        measured = measured_hours(select_measurements(configuration, start, end, now)[0])
        if any(row.value_mwh is not None for row in measured.values()):
            references = _collect(claim, source, start, end, now)
        for day in _day_iterator(claim.start_day, claim.end_day):
            capacity = covering(claim.capacity_rows, day)
            # Known once today's cap is: a missing cap depends on the configuration, not the row.
            day_cap = cast(float, power_limit(configuration, capacity.export_limit_mw))
            hours = comparable_day(
                configuration,
                day,
                measured,
                references,
                source=source,
                dc_capacity_mw=capacity.dc_capacity_mw,
            )
            baseline = state["baseline"]
            daily = (
                daily_comparison(
                    day,
                    hours,
                    factor=1.0 if baseline is None else baseline["factor"],
                    dc_mw=capacity.dc_capacity_mw,
                    cap_mw=day_cap,
                )
                if all(hour.reference for hour in hours)
                else None
            )
            stops = short_stops(
                day,
                hours,
                baseline,
                dc_mw=capacity.dc_capacity_mw,
                cap_mw=day_cap,
                as_of=now,
                reference_source=source,
            )
            good = [hour for hour in hours if hour.reference and hour.valid_actual is not None]
            if claim.recheck_until is not None and day <= claim.recheck_until:
                _track_authoritative(authoritative.setdefault(source, []), good)
            if stops:
                for pending in awaiting_recovery:
                    continuation = continue_stop(pending, stops[0], day)
                    if continuation is not None:
                        stops[0] = continuation
                        awaiting_recovery.remove(pending)
                        break
            for pending in tuple(awaiting_recovery):
                recovered_stop = recover_stop(
                    pending,
                    day,
                    hours,
                    dc_mw=capacity.dc_capacity_mw,
                    cap_mw=day_cap,
                    as_of=pending.observed_through,
                )
                if recovered_stop.ends_at is not None:
                    signals.append(recovered_stop)
                    awaiting_recovery.remove(pending)
            awaiting_recovery.extend(stop for stop in stops if stop.ends_at is None)
            if daily is not None or stops:
                state, recovered = advance_derating(state, day, daily)
                signals.extend(stops)
                if recovered is not None:
                    signals.append(recovered)
                usable = good[-1].ends_at
                bounds = (good[0].starts_at if bounds is None else bounds[0], usable)
                status = DetectionDataStatus.AVAILABLE
            else:
                status = _source_status(hours)
                if claim.today - day <= RECENT_RETRY_DAYS and status in (
                    DetectionDataStatus.MISSING_PRODUCTION,
                    DetectionDataStatus.MISSING_REFERENCE,
                ):
                    break
            processed = day
    for pending in awaiting_recovery:
        stale = recover_stop(
            pending, claim.today, (), dc_mw=current.dc_capacity_mw, cap_mw=cap, as_of=now
        )
        if stale != pending:
            signals.append(stale)
    active = open_derating(state, now)
    if active is not None:
        signals.append(active)
    return ScanResult(
        [_attach_scope(signal, claim, references, authoritative) for signal in signals],
        processed,
        usable,
        state,
        status,
        bounds,
    )


def _evidence_end(signal: OutageSignal) -> datetime:
    recovery = signal.evidence.get("recovery")
    if recovery is None:
        return signal.ends_at or signal.observed_through
    bounds = cast(dict[str, str], recovery)
    return datetime.fromisoformat(bounds.get("ends") or bounds["observed_through"])


@transaction.atomic
def _publish(claim: ScanClaim, result: ScanResult, now: datetime) -> None:
    configuration = claim.configuration
    plant = (
        _eligible_plants().select_for_update(of=("self",)).filter(pk=configuration.plant_id).first()
    )
    if plant is None:
        return
    scan = OutageDetectionScan.objects.select_for_update().get(pk=claim.scan_id, plant=plant)
    if (
        scan.claimed_until != claim.lease_end
        or now >= claim.lease_end
        or scan.checkpoint.get("generation") != claim.generation
    ):
        return
    capacity = latest_capacity(plant.pk)
    if (
        capacity is None
        or capacity.pk != claim.capacity_id
        or plant.current_configuration_id != configuration.pk
        or _meter_identity(configuration)[0] != claim.measured_identity
    ):
        scan.claimed_until = None
        scan.next_scan_at = now
        scan.save(update_fields=("claimed_until", "next_scan_at"))
        return
    if result.signals:
        start = min(signal.starts_at for signal in result.signals)
        end = max(map(_evidence_end, result.signals))
        if result.evaluated_bounds is not None:
            start = min(start, result.evaluated_bounds[0])
            end = max(end, result.evaluated_bounds[1])
        sync_signals(
            plant.pk,
            signals=result.signals,
            evaluated_at=now,
            evidence_start=start,
            evidence_end=end,
        )
    scan.configuration = configuration
    scan.processed_through = result.processed_through
    scan.last_usable_at = result.last_usable_at
    scan.evaluated_at = now
    if result.status != DetectionDataStatus.PENDING:
        scan.data_status = result.status
    scan.checkpoint = StoredCheckpoint(
        detector=result.state,
        meter_identity=claim.measured_identity,
        generation=claim.generation,
        requested_by_id=claim.requested_by_id,
        recheck_until=(
            claim.recheck_until.isoformat()
            if claim.recheck_until is not None
            and (result.processed_through is None or result.processed_through < claim.recheck_until)
            else None
        ),
    )
    scan.claimed_until = None
    behind = result.processed_through == claim.end_day and claim.end_day < claim.today - DAY
    scan.next_scan_at = now + (CATCHUP if behind else RECHECK)
    scan.save()


def deliver_outage_detection(scan_id: int) -> None:
    now = timezone.now()
    if update_windows(now, LEASE):
        return
    claim = _claim(scan_id, now)
    if claim is not None:
        result = evaluate_claim(claim, now)
        _publish(claim, result, timezone.now())
