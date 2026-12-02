from datetime import datetime, timedelta

from django.db.models import DecimalField, Exists, F, OuterRef, QuerySet, Subquery, TextField
from django.db.models.functions import Cast

from pyracast.hosted_weather.models import HostedRun

GRID_CHANGE_AGE = timedelta(days=14)


def grid_cell_changes(now: datetime) -> QuerySet[HostedRun]:
    seen = HostedRun.objects.filter(
        latitude=Cast(
            Cast(OuterRef("latitude"), TextField()), DecimalField(max_digits=5, decimal_places=2)
        ),
        longitude=Cast(
            Cast(OuterRef("longitude"), TextField()), DecimalField(max_digits=5, decimal_places=2)
        ),
        fetched_at__lte=now,
    )
    same_series = HostedRun.objects.filter(
        latitude=OuterRef("latitude"),
        longitude=OuterRef("longitude"),
        mode=OuterRef("mode"),
        model=OuterRef("model"),
        kind=OuterRef("kind"),
        fetched_at__lte=now,
    )
    previous = same_series.filter(first_hour__lt=OuterRef("first_hour")).order_by(
        "-first_hour", "-version"
    )
    newer_version = same_series.filter(
        first_hour=OuterRef("first_hour"), version__gt=OuterRef("version")
    )
    return (
        seen.filter(~Exists(newer_version), first_hour__range=(now - GRID_CHANGE_AGE, now))
        .alias(
            previous_latitude=Subquery(previous.values("cell_latitude")[:1]),
            previous_longitude=Subquery(previous.values("cell_longitude")[:1]),
            previous_height=Subquery(previous.values("elevation_m")[:1]),
        )
        .filter(previous_latitude__isnull=False)
        .exclude(
            cell_latitude=F("previous_latitude"),
            cell_longitude=F("previous_longitude"),
            elevation_m=F("previous_height"),
        )
    )
