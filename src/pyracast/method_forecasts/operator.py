from datetime import date
from math import isfinite
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.core.management.base import CommandError
from django.db import OperationalError, transaction
from django.utils import timezone
from psycopg.errors import LockNotAvailable

from pyracast.accounts.authorization import is_platform_admin
from pyracast.accounts.models import Tenant
from pyracast.plants.models import Plant, PlantMethodFacts
from pyracast.regions.models import Region
from pyracast.update_clock import qualified_zone


def operator(username: str) -> User:
    user = User.objects.filter(username=username).first()
    if user is None or not is_platform_admin(user):
        raise CommandError("An active platform administrator is required.", returncode=2)
    return user


def active_plant(plant_id: int) -> Plant:
    plant = Plant.objects.active().select_related("region").filter(pk=plant_id).first()
    if plant is None:
        raise CommandError(f"Active plant {plant_id} not found.", returncode=2)
    return plant


def store_facts(
    actor: User,
    plant: Plant,
    altitude_m: float,
    history_from: date,
    reason: str,
) -> PlantMethodFacts:
    if not isfinite(altitude_m) or not -12_000 <= altitude_m < 44_331:
        raise CommandError("Enter a supported altitude in metres.", returncode=2)
    reason = reason.strip()
    if not reason:
        raise CommandError("Enter a reason for this revision.", returncode=2)
    try:
        with transaction.atomic():
            Tenant.objects.select_for_update(nowait=True).get(pk=plant.region.tenant_id)
            region = (
                Region.objects.active()
                .select_for_update(nowait=True)
                .filter(pk=plant.region_id)
                .first()
            )
            if region is None:
                raise CommandError("The plant is no longer active.", returncode=2)
            Plant.objects.select_for_update(nowait=True).get(pk=plant.pk)
            current = operator(actor.username)
            if not qualified_zone(region.timezone):
                raise CommandError(
                    f"Forecast updates are not available in time zone {region.timezone}.",
                    returncode=2,
                )
            recorded_at = timezone.now()
            if history_from > recorded_at.astimezone(ZoneInfo(region.timezone)).date():
                raise CommandError("History cannot start in the future.", returncode=2)
            last = PlantMethodFacts.objects.filter(plant=plant).order_by("-revision").first()
            return PlantMethodFacts.objects.create(
                plant=plant,
                revision=1 if last is None else last.revision + 1,
                altitude_m=altitude_m,
                history_from=history_from,
                recorded_at=recorded_at,
                actor=current,
                reason=reason,
            )
    except OperationalError as error:
        if not isinstance(error.__cause__, LockNotAvailable):
            raise
        raise CommandError("The plant is busy. Try again.", returncode=2) from None
