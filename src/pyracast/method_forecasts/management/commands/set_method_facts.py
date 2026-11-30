from datetime import date
from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from ...assemble import canonical_json
from ...operator import active_plant, capacity_facts, operator, store_facts


class Command(BaseCommand):
    help = "Record a revision of the dated facts used by a plant's shadow forecasts."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--plant-id", required=True, type=int)
        parser.add_argument("--altitude-m", required=True, type=float)
        parser.add_argument("--history-from", required=True, type=date.fromisoformat)
        parser.add_argument("--facts", required=True, action="append")
        parser.add_argument("--reason", required=True)

    def handle(self, *args: Any, **options: Any) -> None:
        actor = operator(options["username"])
        plant = active_plant(options["plant_id"])
        first = options["history_from"]
        row = store_facts(
            actor,
            plant,
            options["altitude_m"],
            first,
            capacity_facts(options["facts"], first),
            options["reason"],
        )
        self.stdout.write(
            canonical_json(
                {
                    "id": row.pk,
                    "plant_id": row.plant_id,
                    "revision": row.revision,
                    "altitude_m": row.altitude_m,
                    "history_from": row.history_from,
                    "facts": row.facts,
                    "recorded_at": row.recorded_at,
                    "actor_id": row.actor_id,
                    "reason": row.reason,
                }
            )
        )
