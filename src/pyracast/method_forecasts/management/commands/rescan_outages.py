from datetime import date

from django.core.exceptions import ValidationError
from django.core.management import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from pyracast.method_forecasts.operator import operator
from pyracast.method_forecasts.outage_runtime import request_outage_rescan
from pyracast.plants.models import Plant


class Command(BaseCommand):
    help = "Queue outage detection again after a correction to one plant's historical evidence."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--plant-id", type=int, required=True)
        parser.add_argument("--from-day", type=date.fromisoformat, required=True)

    def handle(
        self, *args: object, username: str, plant_id: int, from_day: date, **options: object
    ) -> None:
        actor = operator(username)
        try:
            first = request_outage_rescan(actor, plant_id, from_day=from_day, now=timezone.now())
        except Plant.DoesNotExist as error:
            raise CommandError("No active approved plant matches that ID.") from error
        except ValidationError as error:
            raise CommandError(error.messages[0]) from error
        self.stdout.write(f"Queued outage history for plant {plant_id} from {first}.")
