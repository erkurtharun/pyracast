from dataclasses import dataclass
from datetime import date, datetime

from django.db.models import F, Q

from pyracast.epias import TIMEZONE
from pyracast.metering.models import (
    EpiasJobStatus,
    OfficialScheduleJob,
    OfficialScheduleSnapshot,
)
from pyracast.metering.official_schedule_scheduler import (
    DAY,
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


def schedule_progress(plant: Plant, first: date, last: date) -> OfficialScheduleProgress:
    mappings = list(
        eligible_mappings()
        .filter(plant=plant, starts_on__lte=last)
        .filter(Q(ends_before__isnull=True) | Q(ends_before__gt=first))
    )
    covered = {
        (mapping.pk, mapping.starts_on + offset * DAY)
        for mapping in mappings
        for offset in range(
            max((first - mapping.starts_on).days, 0),
            (min(last + DAY, mapping.ends_before or last + DAY) - mapping.starts_on).days,
        )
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
    target_mappings = mappings.filter(starts_on__lte=target).filter(
        Q(ends_before__isnull=True) | Q(ends_before__gt=target)
    )
    # Historical mappings can leave out-of-scope snapshots when an open range was closed.
    recent = (
        OfficialScheduleSnapshot.objects.filter(
            mapping__in=mappings,
            target_date__lte=target,
        )
        .filter(Q(mapping__ends_before__isnull=True) | Q(mapping__ends_before__gt=F("target_date")))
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
    mappings = (
        eligible_mappings()
        .filter(plant=plant, starts_on__lte=day)
        .filter(Q(ends_before__isnull=True) | Q(ends_before__gt=day))
    )
    return OfficialScheduleJob.objects.filter(
        mapping__in=mappings, target_date=day, recheck_requested_at__isnull=False
    ).first()
