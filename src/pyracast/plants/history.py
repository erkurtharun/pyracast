from collections.abc import Mapping
from datetime import date, datetime

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.utils import timezone

from pyracast.accounts.authorization import tenant_membership
from pyracast.db import read_snapshot
from pyracast.errors import UNEXPECTED, DomainError, ErrorCode
from pyracast.forecasts.faults import stored_data
from pyracast.forecasts.selection import RequestedMode
from pyracast.plants.forecasting import missing_forecast, require_resolution
from pyracast.plants.issue_choice import Chosen, chosen_days, chosen_forecast
from pyracast.plants.method_outlook import method_outlook
from pyracast.plants.models import Plant
from pyracast.plants.production import plant_today, production_total
from pyracast.regions.models import Region

FORECAST_DAYS = range(-366, 3)


def plant_outlook(
    actor: User,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    target_date: date,
    resolution_minutes: int,
    forecast_id: int | None = None,
    mode: RequestedMode = "auto",
) -> dict[str, object]:
    with read_snapshot():
        tenant_membership(actor, tenant_id)
        region = Region.objects.active().get(pk=region_id, tenant_id=tenant_id)
        plant = Plant.objects.get(pk=plant_id, region=region)
        plant.region = region
        now = timezone.now()
        today = plant_today(plant, now)
        require_resolution(resolution_minutes)
        if (target_date - today).days not in FORECAST_DAYS:
            raise DomainError(ErrorCode.DATE_OUT_OF_RANGE)
        if mode == "best" and target_date >= today:
            raise ValidationError({"selection_mode": [UNEXPECTED]})
        with stored_data("plant", plant.pk, target_date, "outlook"):
            selections = chosen_days(
                plant,
                target_date,
                target_date,
                now=now,
                production=lambda day: production_total(plant, day, now),
                mode=mode,
                forecast_id=forecast_id,
            )
            if forecast_id is not None and target_date not in selections:
                chosen_forecast((), forecast_id)
            return day_outlook(
                plant, target_date, resolution_minutes, now, method_selections=selections
            )


def day_outlook(
    plant: Plant,
    target_date: date,
    resolution_minutes: int,
    now: datetime,
    *,
    method_selections: Mapping[date, Chosen],
) -> dict[str, object]:
    if (selected := method_selections.get(target_date)) is None:
        return missing_forecast(plant, target_date, now)
    return method_outlook(
        plant,
        selected.issue,
        target_date,
        resolution_minutes,
        now,
        past=target_date < plant_today(plant, now),
        selection=selected.selection,
    )
