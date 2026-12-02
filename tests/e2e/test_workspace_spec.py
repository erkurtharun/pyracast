import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from pyracast.forecasts.models import CollectionSchedule, ForecastSnapshot
from pyracast.notifications.models import ReminderSchedule
from pyracast.plants import operations
from pyracast.plants.forecast_archive import forecast_cutoff
from pyracast.plants.forecasting import forecast_payload, power_intervals
from pyracast.plants.models import (
    CalibrationRun,
    ForecastSeries,
    MethodIssue,
    MethodIssueStatus,
    Plant,
    PlantMethodFacts,
    ProductionObservation,
    PublishedSeries,
)
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.transfer import transfer_model
from tests.support.browser import (
    ForecastDays,
    Gateway,
    run_spec,
    seed_accounts,
    seed_forecast_days,
    seed_other_workspace,
)
from tests.support.notifications import schedule_addresses

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


def issue_forecast_days(plant: Plant, days: ForecastDays, actor: User) -> None:
    configuration = plant.current_configuration
    assert configuration is not None
    now = timezone.now()
    series = ForecastSeries.OPEN_BLEND_V2
    facts = PlantMethodFacts.objects.create(
        plant=plant,
        revision=1,
        altitude_m=100,
        history_from=days.history,
        facts=[{"first_day": days.history.isoformat(), "dc_mw": 130, "export_limit_mw": 100}],
        recorded_at=now,
        actor=actor,
        reason="Use the declared plant capacity",
    )
    PublishedSeries.objects.create(
        plant=plant,
        series=series,
        first_day=days.today,
        recorded_at=now,
        actor=actor,
        reason="Publish the issued forecasts",
    )
    model = transfer_model(configuration, None)
    for day in (days.today, days.target):
        snapshot = ForecastSnapshot.objects.get(
            binding=configuration.binding, job__target_date=day, source_kind="forecast"
        )
        payloads = {
            str(resolution): forecast_payload(
                configuration, snapshot, None, day, resolution, model_version=model
            )
            for resolution in (30, 60)
        }
        steps = power_intervals(snapshot, configuration, model_version=model)
        MethodIssue.objects.create(
            plant=plant,
            facts=facts,
            configuration=configuration,
            version=series,
            slot_at=now,
            issued_at=now,
            target_date=day,
            cutoff_at=forecast_cutoff(day, configuration.binding),
            mode="paid",
            status=MethodIssueStatus.ISSUED,
            payloads=payloads,
            outage_scenarios={"30": None, "60": None},
            steps=[
                {
                    "start": row.start.isoformat(),
                    "end": row.end.isoformat(),
                    "power_mw": row.power_mw,
                }
                for row in steps
            ],
        )


def test_a_member_configures_plants_production_and_forecast_mail(
    web_gateway: Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    accounts = seed_accounts()
    system = accounts.system
    days = seed_forecast_days(system)
    other = seed_other_workspace()
    create_plant = operations.create_plant

    def create_with_issues(
        actor: User, tenant_id: int, region_id: int, parameters: PlantParameters
    ) -> Plant:
        plant = create_plant(actor, tenant_id, region_id, parameters)
        issue_forecast_days(plant, days, system.admin)
        return plant

    monkeypatch.setattr(operations, "create_plant", create_with_issues)

    run_spec(
        "workspace.spec.ts",
        web_gateway,
        BROWSER_EMAIL=system.member.email,
        BROWSER_PASSWORD=accounts.password,
        BROWSER_NOW=days.now.isoformat(),
        BROWSER_DATE=days.target.isoformat(),
        BROWSER_TODAY=days.today.isoformat(),
        BROWSER_HISTORY_DATE=days.history.isoformat(),
        BROWSER_OTHER_TENANT=str(other.tenant.pk),
        BROWSER_OTHER_REGION=str(other.region.pk),
    )

    plant = Plant.objects.select_related("current_configuration").get(
        region=system.region, name="Browser plant"
    )
    configuration = plant.current_configuration
    assert configuration is not None
    assert configuration.dc_capacity_mw == 130
    assert configuration.inverter_capacity_mw == 100
    assert configuration.export_limit_mw is None
    assert configuration.revision == 2
    assert configuration.mounting_type == "fixed"
    assert configuration.surface_tilt_degrees == 33
    assert configuration.surface_azimuth_degrees == 180
    system.region.refresh_from_db()
    assert system.region.deleted_at is None
    revisions = list(ProductionObservation.objects.filter(plant=plant).order_by("id"))
    assert [row.energy_mwh for row in revisions] == [1.25, 2.5, 2.5, 1.25]
    assert [row.is_reverted for row in revisions] == [False, False, True, False]
    assert [row.is_current for row in revisions] == [False, False, False, True]
    assert [row.supersedes_id for row in revisions] == [None, *(row.pk for row in revisions[:-1])]
    observation = revisions[-1]
    assert observation.energy_mwh == 1.25
    assert observation.configuration_id != plant.current_configuration_id
    assert observation.configuration.revision == 1
    assert not CalibrationRun.objects.filter(plant=plant).exists()
    schedule = CollectionSchedule.objects.get(region=system.region)
    assert schedule.enabled
    assert schedule.times == ["09:00", "16:00"]
    reminder = ReminderSchedule.objects.get(configured_by=system.member, region=system.region)
    assert reminder.enabled
    assert schedule_addresses(reminder) == [
        "forecast-one@example.test",
        "forecast-two@example.test",
    ]
    assert reminder.times == ["10:00"]
