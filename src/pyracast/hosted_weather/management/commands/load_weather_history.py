import json
import re
from datetime import UTC, date, datetime, time
from time import sleep
from typing import Any
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import DatabaseError
from django.utils.timezone import now

from pyracast.hosted_weather.history import ACCESS_FAILURES, LoadReport, load_history
from pyracast.openmeteo.access import configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.plants.models import Plant

DAY_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
HOUR_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:00Z")


def _days(first: str, newest: str, zone: ZoneInfo) -> tuple[date, datetime]:
    if not DAY_PATTERN.fullmatch(first) or not HOUR_PATTERN.fullmatch(newest):
        raise CommandError("Use --from YYYY-MM-DD and --until YYYY-MM-DDTHH:00Z.", returncode=2)
    try:
        first_day = date.fromisoformat(first)
        until = datetime.fromisoformat(newest)
        midnight = datetime.combine(first_day, time.min, zone).astimezone(UTC)
    except ValueError, OverflowError:
        raise CommandError("Use valid dates for --from and --until.", returncode=2) from None
    if not midnight <= until <= now():
        raise CommandError("--until must be between --from and the current UTC hour.", returncode=2)
    return first_day, until


class Command(BaseCommand):
    help = "Load immutable Open-Meteo history for an active plant's rounded point."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--plant", required=True, type=int)
        parser.add_argument("--from", dest="first_day", required=True)
        parser.add_argument("--until", required=True)
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--max-calls", type=int, default=3_000)

    def handle(self, *args: Any, **options: Any) -> None:
        max_calls: int = options["max_calls"]
        if max_calls < 1:
            raise CommandError("--max-calls must be positive.", returncode=2)
        try:
            plant = Plant.objects.active().select_related("region").get(pk=options["plant"])
            first_day, until = _days(
                options["first_day"], options["until"], ZoneInfo(plant.region.timezone)
            )
            report = load_history(
                plant,
                first_day,
                until,
                access=configured_access(),
                now=now,
                sleep=sleep,
                max_calls=max_calls,
                dry_run=options["dry_run"],
                progress=self._progress,
            )
        except Plant.DoesNotExist:
            raise CommandError("Use the ID of an active plant.", returncode=2) from None
        except OpenMeteoError as error:
            raise CommandError(error.code, returncode=2) from None
        except DatabaseError:
            raise CommandError("storage_failed") from None

        self.stdout.write(json.dumps(report.as_json(), sort_keys=True))
        if report.stopped:
            code = 2 if report.stopped in ACCESS_FAILURES | {"call_budget_exceeded"} else 1
            raise CommandError(
                " ".join(filter(None, (report.stopped, report.reason))), returncode=code
            )

    def _progress(self, report: LoadReport) -> None:
        self.stderr.write(f"stored={report.stored} held={report.held} calls={report.calls}")
