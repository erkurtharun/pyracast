from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import OperationalError, transaction
from django.db.models import Max
from django.utils import timezone
from psycopg.errors import LockNotAvailable

from pyracast.accounts.models import Tenant
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.issued_forecasts import day_issue
from pyracast.plants.models import ForecastSeries, Plant, PublishedSeries
from pyracast.plants.published_series import published_series_by_day
from pyracast.regions.models import Region

from ...assemble import canonical_json
from ...models import MethodSlotJob
from ...operator import active_plant, operator
from ...status import publication_record


def _first_unprepared_day(plant: Plant, today: date) -> date:
    latest_by_timezone = (
        NotificationDelivery.objects.filter(
            schedule__region_id=plant.region_id, prepared_at__isnull=False
        )
        .values_list("binding__timezone")
        .annotate(last_scheduled=Max("scheduled_for"))
    )
    tomorrow = today + timedelta(days=1)
    unprepared = (
        scheduled.astimezone(ZoneInfo(zone)).date() + timedelta(days=2)
        for zone, scheduled in latest_by_timezone
    )
    return max(tomorrow, max(unprepared, default=tomorrow))


def _ready(plant_id: int, series: ForecastSeries, now: datetime, zone: ZoneInfo) -> bool:
    slots = (
        MethodSlotJob.objects.filter(plant_id=plant_id, slot_at__lte=now)
        .order_by("-slot_at")
        .values_list("slot_at", flat=True)[:2]
    )
    for slot in slots:
        slot_day = slot.astimezone(zone).date()
        targets = (slot_day + timedelta(days=1), slot_day + timedelta(days=2))
        if all(
            (issue := day_issue(plant_id, series, target, known_by=now, slot_until=slot))
            is not None
            and issue.slot_at == slot
            for target in targets
        ):
            return True
    return False


def _effective_series_from(plant_id: int, first_day: date) -> dict[date, ForecastSeries]:
    newest: date | None = PublishedSeries.objects.filter(plant_id=plant_id).aggregate(
        latest_day=Max("first_day")
    )["latest_day"]
    last_day = max(first_day, newest or first_day)
    return published_series_by_day(plant_id, first_day, last_day)


def _publish(
    plant: Plant, username: str, series: ForecastSeries, reason: str, immediate: bool
) -> dict[str, object]:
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
            actor = operator(username)
            now = timezone.now()
            zone = ZoneInfo(region.timezone)
            today = now.astimezone(zone).date()
            first_day = today if immediate else _first_unprepared_day(plant, today)
            current = _effective_series_from(plant.pk, first_day)
            if all(effective is series for effective in current.values()):
                raise CommandError("That series is already in force from the first day onward.")
            if series is not ForecastSeries.SOLCAST and not _ready(plant.pk, series, now, zone):
                raise CommandError(
                    "Both forecast days need paid issues from one of the two latest slots."
                )
            row = PublishedSeries.objects.create(
                plant=plant,
                series=series,
                first_day=first_day,
                recorded_at=now,
                actor=actor,
                reason=reason,
            )
    except OperationalError as error:
        if not isinstance(error.__cause__, LockNotAvailable):
            raise
        raise CommandError("The plant is busy. Try again.", returncode=2) from None
    return {**publication_record(row), "previous_series": current[first_day]}


class Command(BaseCommand):
    help = "Record when a plant starts publishing a forecast series."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--plant-id", required=True, type=int)
        parser.add_argument("--series", required=True, choices=ForecastSeries.values)
        parser.add_argument("--reason", required=True)
        parser.add_argument("--now", action="store_true")

    def handle(self, *args: Any, **options: Any) -> None:
        username = options["username"]
        operator(username)
        series = ForecastSeries(options["series"])
        if options["now"] and series is not ForecastSeries.SOLCAST:
            raise CommandError("Use --now only for a rollback to Solcast.", returncode=2)
        reason = options["reason"].strip()
        if not reason:
            raise CommandError("Enter a reason for the publication.", returncode=2)
        plant = active_plant(options["plant_id"])
        result = _publish(plant, username, series, reason, options["now"])
        self.stdout.write(canonical_json(result))
