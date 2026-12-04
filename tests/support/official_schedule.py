from datetime import date, datetime

from pyracast.epias import TIMEZONE
from pyracast.forecasts.validation import validate_binding
from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleSource,
)
from pyracast.plants.approval import approve_region
from pyracast.plants.models import Plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.sites import submit_site
from pyracast.regions.operations import configure_binding
from tests.support.domain import FakeAdapter, System


def automatic_mapping(
    system: System, plant: Plant, first: date, now: datetime
) -> OfficialScheduleMapping:
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=788,
        eic="40W000000000788Y",
        name=plant.region.name,
        connected_by=system.admin,
    )
    revision = EpiasConnectionRevision.objects.create(
        connection=connection,
        revision=connection.revision,
        provider_plant_id=connection.provider_plant_id,
        eic=connection.eic,
        connected_at=now,
    )
    mapping = OfficialScheduleMapping.objects.create(
        plant=plant,
        starts_on=first,
        source=OfficialScheduleSource.EPIAS_PMS,
        connection_revision=revision,
        plant_eic=revision.eic,
        pms_plant_id=71,
    )
    mapping.units.create(
        organization_id=31, uevcb_id=843, uevcb_eic="40W000000000843Z", name=plant.region.name
    )
    return mapping


def stored_snapshot(
    mapping: OfficialScheduleMapping, day: date, now: datetime
) -> OfficialScheduleSnapshot:
    return OfficialScheduleSnapshot.objects.create(
        mapping=mapping, target_date=day, retrieved_at=now, content_sha256="0" * 64
    )


def verified_schedule(
    system: System,
    first: date,
    now: datetime,
    *,
    name: str = "Verified solar plant",
    site_id: str = "verified-solar-plant",
) -> OfficialScheduleMapping:
    region = submit_site(
        system.member,
        system.tenant.pk,
        PlantParameters(name=name, dc_capacity_mw=15, export_limit_mw=10),
        latitude=39,
        longitude=29,
        timezone=TIMEZONE.key,
    )
    binding = configure_binding(
        system.admin,
        region.pk,
        provider_account_id=system.account.pk,
        site_id=site_id,
        capacity_kw=1,
        capacity_semantics_verified=True,
    )
    validate_binding(system.admin, binding.pk, FakeAdapter(), now)
    approve_region(system.admin, region.pk, binding.pk, now)
    return automatic_mapping(system, Plant.objects.get(region=region), first, now)
