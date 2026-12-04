from datetime import date, datetime, timedelta

import pytest
from django.utils import timezone

from pyracast.epias import (
    CREDENTIALS_MISSING,
    TIMEZONE,
    EpiasClient,
    EpiasCredentialsError,
    EpiasScheduleUnit,
)
from pyracast.forecasts.validation import validate_binding
from pyracast.metering import official_schedules
from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSource,
)
from pyracast.plants.approval import approve_region
from pyracast.plants.models import Plant
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.sites import submit_site
from pyracast.platform_admin import official_schedule_catalog
from pyracast.regions.operations import configure_binding
from tests.support.browser import Gateway, run_spec, seed_accounts
from tests.support.domain import FakeAdapter, System

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


class _Catalog(EpiasClient):
    def __init__(self) -> None:
        self.lookups = 0

    def schedule_units(
        self, organization_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        assert organization_id == 31
        self.lookups += 1
        if self.lookups == 1:
            raise EpiasCredentialsError(CREDENTIALS_MISSING)
        return (
            EpiasScheduleUnit(841, "40W000000000841Z", "Verified solar block"),
            EpiasScheduleUnit(842, "40W000000000842Z", "Other market unit"),
        )


def _verified_schedule(system: System, first: date, now: datetime) -> OfficialScheduleMapping:
    region = submit_site(
        system.member,
        system.tenant.pk,
        PlantParameters(name="Verified solar plant", dc_capacity_mw=15, export_limit_mw=10),
        latitude=39,
        longitude=29,
        timezone=TIMEZONE.key,
    )
    binding = configure_binding(
        system.admin,
        region.pk,
        provider_account_id=system.account.pk,
        site_id="verified-solar-plant",
        capacity_kw=1,
        capacity_semantics_verified=True,
    )
    validate_binding(system.admin, binding.pk, FakeAdapter(), now)
    approve_region(system.admin, region.pk, binding.pk, now)
    connection = EpiasConnection.objects.create(
        plant=Plant.objects.get(region=region),
        provider_plant_id=788,
        eic="40W000000000788Y",
        name=region.name,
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
        plant=connection.plant,
        starts_on=first,
        source=OfficialScheduleSource.EPIAS_PMS,
        connection_revision=revision,
        plant_eic=revision.eic,
        pms_plant_id=71,
    )
    mapping.units.create(
        organization_id=31, uevcb_id=843, uevcb_eic="40W000000000843Z", name=region.name
    )
    return mapping


def test_operator_recovers_market_catalog_and_queues_bounded_history(
    web_gateway: Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    accounts = seed_accounts()
    system = accounts.system
    now = timezone.now()
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), now)
    approve_region(system.admin, system.region.pk, system.binding.pk, now)
    plant = create_plant(
        system.member,
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Browser solar plant", dc_capacity_mw=16, export_limit_mw=12),
    )
    catalog = _Catalog()
    monkeypatch.setattr(official_schedule_catalog, "get_epias_client", lambda: catalog)
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: catalog)
    today = now.astimezone(TIMEZONE).date()
    first, last = today - timedelta(days=2), today - timedelta(days=1)
    verified = _verified_schedule(system, first, now)
    run_spec(
        "official-schedules.spec.ts",
        web_gateway,
        BROWSER_CONSOLE_EMAIL=accounts.console.email,
        BROWSER_ADMIN_PASSWORD=accounts.password,
        BROWSER_CONSOLE_RECOVERY_CODES=accounts.console_codes,
        BROWSER_KGUP_REGION=str(system.region.pk),
        BROWSER_KGUP_VERIFIED_REGION=str(verified.plant.region_id),
        BROWSER_KGUP_FIRST=first.isoformat(),
        BROWSER_KGUP_LAST=last.isoformat(),
    )
    mapping = OfficialScheduleMapping.objects.get(plant=plant)
    [selected] = list(mapping.units.all())
    assert (mapping.starts_on, selected.uevcb_id) == (first, 841)
    assert set(
        OfficialScheduleJob.objects.filter(mapping=mapping).values_list("target_date", flat=True)
    ) == {first, last}
    assert set(
        OfficialScheduleJob.objects.filter(mapping=verified).values_list("target_date", flat=True)
    ) == {first, last}
    assert not verified.basis_confirmations.exists()
    assert catalog.lookups == 3
