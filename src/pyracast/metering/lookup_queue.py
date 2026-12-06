from datetime import datetime

from django.db.models import F, Q
from django.db.models.functions import Coalesce

from pyracast.metering.lookup_models import EicLookup, LookupOutcome


def lookup_candidate(now: datetime) -> tuple[datetime, int] | None:
    automatic = Q(
        verification__isnull=True,
        manual_only=False,
        outcome=LookupOutcome.PENDING,
        available_at__lte=now,
    ) & (Q(lease_token__isnull=True) | Q(lease_expires_at__lte=now))
    manual = Q(verification__available_at__lte=now) & (
        Q(verification__lease_token__isnull=True) | Q(verification__lease_expires_at__lte=now)
    )
    return (
        EicLookup.objects.filter(
            automatic | manual,
            retired_at__isnull=True,
            plant__region__deleted_at__isnull=True,
            parameters_revision=F("plant__parameters_revision"),
        )
        .annotate(due_at=Coalesce("verification__available_at", "available_at"))
        .order_by("due_at", "pk")
        .values_list("due_at", "pk")
        .first()
    )
