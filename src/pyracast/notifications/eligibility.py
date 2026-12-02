from collections.abc import Iterable

from django.db.models import Q

from pyracast.connections.models import SiteBinding
from pyracast.regions.models import Region, approved_at_current_revision


def _notifiable() -> Q:
    return approved_at_current_revision()


def binding_can_notify(binding: SiteBinding) -> bool:
    return (
        Region.objects.active()
        .filter(_notifiable(), pk=binding.region_id, approved_binding_id=binding.pk)
        .exists()
    )


def notifiable_regions(region_ids: Iterable[int]) -> set[int]:
    return set(
        Region.objects.active()
        .filter(_notifiable(), pk__in=list(region_ids))
        .values_list("pk", flat=True)
    )
