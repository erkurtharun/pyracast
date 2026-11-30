from datetime import datetime
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from pyracast.db import read_snapshot

from ...assemble import canonical_json
from ...operator import active_plant, operator
from ...status import export_inputs, status


class Command(BaseCommand):
    help = "Inspect shadow forecast issues or replay the inputs recorded for a slot."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--plant-id", required=True, type=int)
        parser.add_argument("--slots", type=int, default=5)
        parser.add_argument("--export-inputs", type=datetime.fromisoformat)

    def handle(self, *args: Any, **options: Any) -> None:
        operator(options["username"])
        plant = active_plant(options["plant_id"])
        export = options["export_inputs"]
        if export is not None:
            if export.utcoffset() is None:
                raise CommandError("The slot must include a UTC offset.", returncode=2)
            result = export_inputs(plant, export)
        else:
            limit = options["slots"]
            if limit < 1:
                raise CommandError("The number of slots must be positive.", returncode=2)
            with read_snapshot():
                result = status(plant, limit)
        self.stdout.write(canonical_json(result))
