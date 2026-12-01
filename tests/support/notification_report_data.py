import pytest
from django.utils import timezone

from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.models import Plant
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from tests.support.domain import NOW, System
from tests.support.notification_preparation import complete_saved
from tests.support.notifications import SLOT, configured


def report_delivery(
    monkeypatch: pytest.MonkeyPatch, *, with_snapshot: bool = True
) -> tuple[System, Plant, NotificationDelivery]:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, _ = configured()
    plant = create_plant(
        system.member,
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Electrical plant", dc_capacity_mw=130, export_limit_mw=100),
    )
    if with_snapshot:
        return system, plant, saved_delivery(system)
    return system, plant, NotificationDelivery.objects.get(pk=enqueue_due(SLOT)[0])


def region_delivery(monkeypatch: pytest.MonkeyPatch) -> tuple[System, NotificationDelivery]:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, _ = configured()
    return system, saved_delivery(system)


def saved_delivery(system: System) -> NotificationDelivery:
    snapshot = complete_saved(system)
    delivery = NotificationDelivery.objects.get(pk=enqueue_due(SLOT)[0])
    delivery.snapshot = snapshot
    return delivery
