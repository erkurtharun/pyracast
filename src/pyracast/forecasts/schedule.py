from datetime import datetime
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.translation import gettext

from pyracast.accounts.authorization import tenant_membership
from pyracast.accounts.models import WorkspaceRole
from pyracast.errors import UNEXPECTED
from pyracast.forecasts.jobs.ready import WAITING
from pyracast.forecasts.models import (
    CollectionEndpoint,
    CollectionJob,
    CollectionJobError,
    CollectionJobStatus,
    CollectionSchedule,
)
from pyracast.forecasts.timing import default_times
from pyracast.local_time import CLOCK_PATTERN
from pyracast.regions.audit import record_audit
from pyracast.regions.models import AuditAction, Region

MAX_UPDATE_TIMES = 9


def get_schedule(tenant_id: int, region_id: int, now: datetime) -> CollectionSchedule:
    region = (
        Region.objects.active()
        .select_related("approved_binding", "collectionschedule")
        .only(
            "status",
            "revision",
            "timezone",
            "approved_binding__region_revision",
            "collectionschedule",
        )
        .get(pk=region_id, tenant_id=tenant_id)
    )
    try:
        return region.collectionschedule
    except CollectionSchedule.DoesNotExist:
        return CollectionSchedule(
            region=region, enabled=True, times=default_times(), effective_from=now
        )


def configure_schedule(
    actor: User, tenant_id: int, region_id: int, *, enabled: bool, times: list[str], now: datetime
) -> CollectionSchedule:
    if now.tzinfo is None:
        raise ValidationError("An aware timestamp is required.")
    with transaction.atomic():
        tenant_membership(actor, tenant_id, role=WorkspaceRole.ADMIN, lock=True)
        region = (
            Region.objects.active()
            .select_for_update(of=("self",))
            .select_related("approved_binding")
            .only("status", "revision", "timezone", "approved_binding__region_revision")
            .get(pk=region_id, tenant_id=tenant_id)
        )
        if len(times) != len(set(times)):
            raise ValidationError(gettext("Use each update time once."))
        if len(times) > MAX_UPDATE_TIMES:
            raise ValidationError(
                gettext("Choose at most %(limit)s update times."),
                params={"limit": MAX_UPDATE_TIMES},
            )
        if any(CLOCK_PATTERN.fullmatch(clock) is None for clock in times):
            raise ValidationError(UNEXPECTED)
        # The intent is kept in every approval state; readers gate collection on the binding.
        if enabled and not times:
            raise ValidationError(
                gettext("Add at least one update time to update forecasts automatically.")
            )
        times = sorted(times)
        existing = CollectionSchedule.objects.filter(region=region).first()
        if existing is not None and existing.enabled == enabled and existing.times == times:
            existing.region = region
            return existing
        schedule, _ = CollectionSchedule.objects.update_or_create(
            region=region,
            defaults={"enabled": enabled, "times": times, "effective_from": now},
        )
        unclaimed = CollectionJob.objects.filter(
            binding__region=region,
            status__in=WAITING,
        )
        if enabled:
            zone = ZoneInfo(region.timezone)
            retained = [
                pk
                for pk, endpoint, slot, target in unclaimed.values_list(
                    "pk", "endpoint", "scheduled_for", "target_date"
                )
                if (
                    endpoint != CollectionEndpoint.FORECASTS
                    and target != slot.astimezone(zone).date()
                )
                or slot.astimezone(zone).strftime("%H:%M") in times
            ]
            unclaimed = unclaimed.exclude(pk__in=retained)
        unclaimed.update(
            status=CollectionJobStatus.STALE,
            last_error=CollectionJobError.SCHEDULE_CHANGED,
            lease_token=None,
            lease_expires_at=None,
        )
        record_audit(
            actor=actor,
            region=region,
            action=AuditAction.COLLECTION_SCHEDULE_UPDATED,
            revision=region.revision,
        )
        schedule.region = region
        return schedule
