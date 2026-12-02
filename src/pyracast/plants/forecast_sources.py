from datetime import datetime
from typing import Any, cast

from pyracast.forecasts.composition import (
    ForecastComposition,
    ForecastVintage,
    compose_forecasts,
)
from pyracast.forecasts.models import ForecastSnapshot
from pyracast.forecasts.sources import snapshot_rows
from pyracast.plants.models import PlantConfiguration


def compose_snapshots(
    snapshots: list[ForecastSnapshot], start: datetime, end: datetime
) -> ForecastComposition:
    return compose_forecasts(
        [
            ForecastVintage(
                snapshot.pk,
                cast(datetime, snapshot.coverage_start),
                cast(datetime, snapshot.coverage_end),
                snapshot_rows(snapshot),
            )
            for snapshot in snapshots
        ],
        start,
        end,
    )


def replay_composition(
    provenance: dict[str, Any], configuration: PlantConfiguration, start: datetime, end: datetime
) -> tuple[ForecastComposition, list[ForecastSnapshot]] | None:
    identifiers = provenance.get("source_snapshot_ids")
    if identifiers is None:
        return None
    if provenance.get("selection_policy") in (
        "estimated-actuals-then-forecast-v1",
        "native-estimated-actuals-coverage-v1",
    ):
        from pyracast.forecasts.intraday import replay_intraday_composition

        return replay_intraday_composition(provenance, configuration.binding_id)
    snapshots = ForecastSnapshot.objects.filter(
        pk__in=identifiers, job__binding_id=configuration.binding_id, source_kind="forecast"
    ).defer("raw_payload")
    indexed = {snapshot.pk: snapshot for snapshot in snapshots}
    ordered = [indexed[identifier] for identifier in identifiers]
    return compose_snapshots(ordered, start, end), ordered
