from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from django.db.models import Q

from pyracast.epias import TIMEZONE
from pyracast.metering.models import (
    EpiasConnection,
    EpiasJobStatus,
    OfficialScheduleDiscoveryError,
    OfficialScheduleJob,
    OfficialScheduleSnapshot,
    OfficialScheduleSource,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_precedence import (
    preferred_schedule_days,
    preferred_schedule_mappings,
    preferred_schedule_snapshots,
)
from pyracast.metering.official_schedule_scheduler import (
    DAY,
    eligible_collection_mappings,
    eligible_mappings,
)
from pyracast.plants.models import Plant


@dataclass(frozen=True)
class OfficialScheduleProgress:
    requested: int
    archived: int
    queued: int
    unavailable: int
    failed: int
    unconfigured: int

    @property
    def missing(self) -> int:
        return self.requested - self.archived


@dataclass(frozen=True)
class OfficialScheduleStatus:
    next_date: date
    next_mapped: bool
    next_snapshot: OfficialScheduleSnapshot | None
    next_job: OfficialScheduleJob | None
    latest_archive: OfficialScheduleSnapshot | None


type CollectionStatus = Literal[
    "verified", "manual", "review", "unavailable", "pending", "historical", "disconnected"
]


@dataclass(frozen=True, slots=True)
class OfficialScheduleCollection:
    status: CollectionStatus
    history_available: bool


def schedule_collection(
    plant: Plant, today: date, discovery: ScheduleDiscoveryJob | None
) -> OfficialScheduleCollection:
    mappings = eligible_collection_mappings().filter(plant=plant, starts_on__lte=today)
    source = preferred_schedule_mappings(mappings, today).values_list("source", flat=True).first()
    history_available = source is not None or mappings.exists()
    reason = discovery.last_error if discovery else ""
    status: CollectionStatus
    if source == OfficialScheduleSource.MANUAL:
        status = "manual"
    elif reason in (
        OfficialScheduleDiscoveryError.UNMATCHED,
        OfficialScheduleDiscoveryError.AMBIGUOUS,
        OfficialScheduleDiscoveryError.MAPPING_CHANGED,
    ):
        status = "review"
    elif source == OfficialScheduleSource.EPIAS_PMS:
        status = "verified"
    elif reason in (
        OfficialScheduleDiscoveryError.PROVIDER_FAILURE,
        OfficialScheduleDiscoveryError.CREDENTIALS_UNAVAILABLE,
    ):
        status = "unavailable"
    elif discovery and discovery.status == EpiasJobStatus.SUCCEEDED:
        status = "review"
    elif EpiasConnection.objects.filter(plant=plant, enabled=True).exists():
        status = "pending"
    elif history_available:
        status = "historical"
    else:
        status = "disconnected"
    return OfficialScheduleCollection(status, history_available)


def schedule_progress(plant: Plant, first: date, last: date) -> OfficialScheduleProgress:
    mappings = list(
        eligible_mappings()
        .filter(plant=plant, starts_on__lte=last)
        .filter(Q(ends_before__isnull=True) | Q(ends_before__gt=first))
    )
    covered = {
        (mapping.pk, day) for day, mapping in preferred_schedule_days(mappings, first, last).items()
    }
    dates = (first, last)
    mapping_ids = [mapping.pk for mapping in mappings]
    archived = covered.intersection(
        OfficialScheduleSnapshot.objects.filter(
            mapping_id__in=mapping_ids, target_date__range=dates
        ).values_list("mapping_id", "target_date")
    )
    rows = OfficialScheduleJob.objects.filter(
        mapping_id__in=mapping_ids, target_date__range=dates
    ).values_list("mapping_id", "target_date", "status")
    states: dict[EpiasJobStatus, set[tuple[int, date]]] = {
        status: set()
        for status in (
            EpiasJobStatus.PENDING,
            EpiasJobStatus.RUNNING,
            EpiasJobStatus.AWAITING_PUBLICATION,
            EpiasJobStatus.FAILED,
        )
    }
    for mapping_id, day, status in rows:
        identity = (mapping_id, day)
        if status in states and identity in covered and identity not in archived:
            states[EpiasJobStatus(status)].add(identity)
    requested = (last - first).days + 1
    return OfficialScheduleProgress(
        requested=requested,
        archived=len(archived),
        queued=len(states[EpiasJobStatus.PENDING]) + len(states[EpiasJobStatus.RUNNING]),
        unavailable=len(states[EpiasJobStatus.AWAITING_PUBLICATION]),
        failed=len(states[EpiasJobStatus.FAILED]),
        unconfigured=requested - len(covered),
    )


def schedule_status(plant: Plant, now: datetime) -> OfficialScheduleStatus:
    local = now.astimezone(TIMEZONE)
    target = local.date() + DAY
    mappings = eligible_mappings().filter(plant=plant)
    target_mappings = preferred_schedule_mappings(mappings, target)
    recent = (
        preferred_schedule_snapshots(
            OfficialScheduleSnapshot.objects.filter(mapping__in=mappings, target_date__lte=target)
        )
        .defer("unit_series")
        .order_by("-target_date", "-retrieved_at")
    )
    return OfficialScheduleStatus(
        next_date=target,
        next_mapped=target_mappings.exists(),
        next_snapshot=recent.filter(target_date=target).first(),
        next_job=OfficialScheduleJob.objects.filter(
            mapping__in=target_mappings, target_date=target
        ).first(),
        latest_archive=recent.first(),
    )


def schedule_recheck(plant: Plant, day: date) -> OfficialScheduleJob | None:
    mappings = preferred_schedule_mappings(eligible_mappings().filter(plant=plant), day)
    return OfficialScheduleJob.objects.filter(
        mapping__in=mappings, target_date=day, recheck_requested_at__isnull=False
    ).first()
