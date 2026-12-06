from dataclasses import dataclass

from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone

from pyracast.accounts.authorization import require_platform_admin
from pyracast.epias import EpiasClient
from pyracast.errors import DomainError, ErrorCode
from pyracast.metering.client import get_epias_client
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasJobStatus,
)
from pyracast.plants.events import record_plant_event
from pyracast.plants.models import Plant, PlantEventAction
from pyracast.plants.operations import configuration_is_current
from pyracast.regions.models import Region


def _lock_platform_admin(actor: User) -> None:
    # The person's account before the workspace's rows, the order of member removal and erasure;
    # the lock keeps the actor a platform administrator until the change commits. No key update:
    # a workspace writer that commits a row naming this person does not wait for it.
    require_platform_admin(User.objects.select_for_update(no_key=True).get(pk=actor.pk))


@dataclass(frozen=True)
class EpiasConnect:
    connection: EpiasConnection
    changed: bool


@dataclass(frozen=True)
class VerifiedMeter:
    eic: str
    provider_plant_id: int
    settlement_plant_id: int | None
    name: str


def _verify_identity(
    provider: EpiasClient, provider_plant_id: int, expected_eic: str
) -> VerifiedMeter:
    candidates = provider.list_plants()
    selected = next((p for p in candidates if p.id == provider_plant_id), None)
    eic = expected_eic.strip()
    if selected is None or selected.eic != eic:
        raise DomainError(ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH)
    settlement = provider.resolve_settlement_plant(eic)
    return VerifiedMeter(eic, selected.id, settlement.id if settlement else None, selected.name)


def connect_epias(
    plant_id: int,
    *,
    actor: User,
    provider_plant_id: int,
    expected_eic: str,
    client: EpiasClient | None = None,
) -> EpiasConnect:
    require_platform_admin(actor)
    plant = Plant.objects.active().select_related("region").get(pk=plant_id)
    if isinstance(provider_plant_id, bool) or provider_plant_id <= 0 or not expected_eic.strip():
        raise DomainError(ErrorCode.INVALID_EPIAS_PLANT)
    if plant.current_configuration is None or not configuration_is_current(
        plant.current_configuration
    ):
        raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
    identity = _verify_identity(client or get_epias_client(), provider_plant_id, expected_eic)
    with transaction.atomic():
        _lock_platform_admin(actor)
        Region.objects.select_for_update().get(pk=plant.region_id)
        plant = Plant.objects.select_for_update().get(pk=plant.pk)
        if (
            plant.region.deleted_at is not None
            or plant.current_configuration is None
            or not configuration_is_current(plant.current_configuration)
        ):
            raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
        return _write_connection(plant, identity, actor)


def _write_connection(plant: Plant, identity: VerifiedMeter, actor: User) -> EpiasConnect:
    connection = EpiasConnection.objects.select_for_update().filter(plant=plant).first()
    if connection is not None and (
        connection.enabled,
        connection.provider_plant_id,
        connection.eic,
        connection.settlement_plant_id,
    ) == (True, identity.provider_plant_id, identity.eic, identity.settlement_plant_id):
        return EpiasConnect(connection, changed=False)
    if connection is None:
        connection = EpiasConnection(plant=plant, connected_by=actor)
    else:
        connection.revision += 1
        _supersede_open_collection_jobs(connection)
    connection.provider_plant_id = identity.provider_plant_id
    connection.settlement_plant_id = identity.settlement_plant_id
    connection.settlement_checked_at = timezone.now()
    connection.eic = identity.eic
    connection.name = identity.name
    connection.connected_by = actor
    connection.enabled = True
    connection.save()
    event = record_plant_event(
        plant_id=plant.pk,
        actor=actor,
        action=PlantEventAction.EPIAS_CONNECTED,
        details={
            "provider_plant_id": connection.provider_plant_id,
            "eic": connection.eic,
            "revision": connection.revision,
        },
    )
    EpiasConnectionRevision.objects.create(
        connection=connection,
        revision=connection.revision,
        provider_plant_id=connection.provider_plant_id,
        eic=connection.eic,
        connected_at=event.created_at,
    )
    from pyracast.metering.scheduler import enqueue_connection

    enqueue_connection(connection, timezone.now(), initial=True)
    return EpiasConnect(connection, changed=True)


def _supersede_open_collection_jobs(connection: EpiasConnection) -> None:
    EpiasCollectionJob.objects.filter(
        connection=connection,
        status__in=(EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING),
    ).update(status=EpiasJobStatus.SUPERSEDED, lease_token=None, lease_expires_at=None)


def disconnect_epias(plant_id: int, *, actor: User) -> bool:
    require_platform_admin(actor)
    plant = Plant.objects.active().select_related("region").get(pk=plant_id)
    with transaction.atomic():
        _lock_platform_admin(actor)
        Region.objects.select_for_update().get(pk=plant.region_id)
        Plant.objects.select_for_update().get(pk=plant.pk)
        connection = EpiasConnection.objects.select_for_update().filter(plant=plant).first()
        if connection is None or not connection.enabled:
            return False
        connection.enabled = False
        connection.save(update_fields=("enabled", "updated_at"))
        record_plant_event(
            plant_id=plant.pk,
            actor=actor,
            action=PlantEventAction.EPIAS_DISCONNECTED,
            details={
                "provider_plant_id": connection.provider_plant_id,
                "eic": connection.eic,
                "revision": connection.revision,
            },
        )
        _supersede_open_collection_jobs(connection)
    return True
