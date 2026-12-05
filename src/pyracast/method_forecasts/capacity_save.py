from dataclasses import replace

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from pyracast.accounts.authorization import authorize_workspace_admin
from pyracast.errors import DomainError, ErrorCode
from pyracast.method_forecasts.outage_runtime import recheck_capacity_history
from pyracast.plants.calibration_runs import SupersedeReason, supersede_open_runs
from pyracast.plants.capacity import (
    Add,
    Correct,
    Operation,
    apply,
    capacity_rows,
    details,
    first_difference,
    local_day,
    record_capacity,
)
from pyracast.plants.events import record_plant_event
from pyracast.plants.models import (
    CapacityOrigin,
    Plant,
    PlantCapacity,
    PlantCapacityRow,
    PlantEventAction,
)
from pyracast.plants.operations import EDIT_BLOCK_MESSAGES, _locked_plant, plant_edit_block
from pyracast.regions.models import Region


def save_capacity(
    actor: User,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    revision: int,
    operation: Operation,
    *,
    platform: bool = False,
) -> Plant:
    with transaction.atomic():
        authorize_workspace_admin(actor, tenant_id, platform=platform)
        region = Region.objects.active().select_for_update().get(pk=region_id, tenant_id=tenant_id)
        plant = _locked_plant(pk=plant_id, region=region)
        plant.region = region
        if block := plant_edit_block(region):
            raise DomainError(ErrorCode.PLANT_EDIT_BLOCKED, EDIT_BLOCK_MESSAGES[block])
        latest = PlantCapacity.objects.filter(plant=plant).latest("revision")
        before = capacity_rows(latest)
        if platform and (
            not isinstance(operation, Correct)
            or plant.current_configuration_id is not None
            or operation.row.entry != before[0].entry
        ):
            raise DomainError(ErrorCode.INVALID_REQUEST)
        if revision == latest.revision:
            base = before
        else:
            original = PlantCapacity.objects.filter(plant=plant, revision=revision).first()
            if original is None:
                raise DomainError(ErrorCode.INVALID_REQUEST, field="revision")
            base = capacity_rows(original)
        if isinstance(operation, Add):
            highest = PlantCapacityRow.objects.filter(capacity__plant=plant).aggregate(
                last=Max("entry")
            )["last"]
            operation = Add(replace(operation.row, entry=highest + 1))
        now = timezone.now()
        today = local_day(now, region.timezone)
        after = apply(operation, base, before, today=today, plant=plant)
        if after is not None:
            stored = record_capacity(
                plant,
                after,
                actor=actor,
                revision=latest.revision + 1,
                recorded_at=now,
                origin=CapacityOrigin.PLATFORM if platform else CapacityOrigin.WORKSPACE,
            )
            record_plant_event(
                PlantEventAction.CAPACITY_CHANGED,
                plant_id=plant.pk,
                actor=actor,
                details={
                    "revision": stored.revision,
                    "operation": type(operation).__name__.lower(),
                    "before": [details(row) for row in before],
                    "after": [details(row) for row in after],
                },
            )
            supersede_open_runs([plant.pk], SupersedeReason.CAPACITY_CHANGED, now)
            if (changed := first_difference(before, after)) is not None and changed <= today:
                recheck_capacity_history(plant, changed, now)
        return plant
