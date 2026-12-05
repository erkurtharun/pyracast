from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from pyracast.incidents.detection_state import OutageDetectionScan
from pyracast.incidents.operations import save_incident
from pyracast.method_forecasts.outage_runtime import _claim, _publish, evaluate_claim
from pyracast.plants.activation import activate_calibration
from pyracast.plants.forecasting import power_intervals
from pyracast.plants.models import PlantConfiguration, PlantEvent
from pyracast.plants.numerics import MODEL_VERSION
from pyracast.plants.operations import request_calibration
from pyracast.plants.production_changes import PreparedChange, capacity_warnings
from pyracast.plants.training import run_calibration
from tests.support.api import verified_admin
from tests.support.errors import raises_code
from tests.support.plant_capacity import (
    FUTURE,
    MORNING,
    SECOND,
    TODAY,
    CapacitySite,
)
from tests.support.plant_capacity import (
    capacity_site as capacity_site,
)
from tests.support.plant_operations import ready_run, request_run, snapshot_for
from tests.support.plant_training import history

pytestmark = pytest.mark.django_db(transaction=True)

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def incident_values(available_dc_mw: float) -> dict[str, Any]:
    return {
        "kind": "panels",
        "title": "Unavailable panels",
        "notes": "",
        "starts_at": datetime(2026, 3, 1, 10, tzinfo=UTC),
        "ends_at": None,
        "available_dc_mw": available_dc_mw,
        "available_export_mw": None,
        "available_inverter_mw": None,
    }


def test_outages_use_the_panel_capacity_in_force_when_they_start(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    scope = (site.system.member, site.system.tenant.pk, site.system.region.pk, site.plant.pk)
    with raises_code("incident_capacity_exceeded"):
        save_incident(*scope, **incident_values(122))
    incident = save_incident(*scope, **incident_values(60))
    assert incident.declared_dc_mw == 121.08
    result = site.save("correct", entry=2, **(SECOND | {"dc_capacity_mw": 131}))
    assert result.status_code == 200, result.content
    incident.refresh_from_db()
    assert incident.declared_dc_mw == 121.08


def test_capacity_history_corrections_rewind_the_scan_to_the_first_changed_day(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    scan, _ = OutageDetectionScan.objects.update_or_create(
        plant=site.plant,
        defaults={
            "configuration_id": site.plant.current_configuration_id,
            "next_scan_at": MORNING,
            "processed_through": TODAY - DAY,
        },
    )
    response = site.save("correct", entry=2, **(SECOND | {"first_day": "2026-03-06"}))
    assert response.status_code == 200, response.content
    scan.refresh_from_db()
    assert scan.processed_through == date(2026, 3, 5)
    assert scan.checkpoint["recheck_until"] == (TODAY - DAY).isoformat()
    before = scan.checkpoint
    response = site.save("add", revision=2, **FUTURE)
    assert response.status_code == 200, response.content
    scan.refresh_from_db()
    assert scan.checkpoint == before


def test_a_scan_claimed_before_a_capacity_save_cannot_publish(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    scan, _ = OutageDetectionScan.objects.update_or_create(
        plant=site.plant,
        defaults={
            "configuration_id": site.plant.current_configuration_id,
            "next_scan_at": MORNING,
            "processed_through": TODAY - 2 * DAY,
        },
    )
    claim = _claim(scan.pk, MORNING)
    assert claim is not None
    evaluated = evaluate_claim(claim, MORNING)
    response = site.save("add", **FUTURE)
    assert response.status_code == 200, response.content
    _publish(claim, evaluated, MORNING)
    scan.refresh_from_db()
    assert scan.processed_through == TODAY - 2 * DAY
    assert scan.next_scan_at <= MORNING
    assert scan.claimed_until is None


def test_calibration_window_cannot_start_before_the_current_capacity_row(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    configuration_id = site.plant.current_configuration_id
    assert configuration_id is not None
    with pytest.raises(ValidationError, match=r"Choose a period that starts on .+ or later\."):
        request_calibration(
            site.system.admin,
            site.system.tenant.pk,
            site.system.region.pk,
            site.plant.pk,
            configuration_id=configuration_id,
            start_date=date(2026, 3, 1),
            end_date=date(2026, 3, 10),
        )


def test_a_calibration_of_an_older_capacity_list_cannot_be_activated(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    old = ready_run(site.system, site.plant)
    response = site.save("add", **FUTURE)
    assert response.status_code == 200, response.content
    with pytest.raises(ValidationError, match="no longer"):
        activate_calibration(
            site.system.admin, site.system.tenant.pk, site.system.region.pk, site.plant.pk, old.pk
        )
    run = request_run(site.system, site.plant)
    assert run.capacity.revision == 2


def test_a_run_without_a_capacity_pin_is_superseded_at_claim(capacity_site: CapacitySite) -> None:
    site = capacity_site
    run = request_run(site.system, site.plant)
    model = type(run)
    if hasattr(model, "capacity"):
        model.objects.filter(pk=run.pk).update(**{"capacity_id": None})
    run_calibration(run.pk, MORNING)
    run.refresh_from_db()
    assert run.status == "superseded"
    completion = PlantEvent.objects.get(plant=site.plant, action="calibration_completed")
    assert completion.details["reason"] == "capacity_changed"


def test_calibration_normalizes_by_the_current_capacity_row(capacity_site: CapacitySite) -> None:
    site = capacity_site
    PlantConfiguration.objects.filter(pk=site.plant.current_configuration_id).update(
        dc_capacity_mw=130
    )
    history(site.system, site.plant)
    run = request_run(site.system, site.plant)
    assert run_calibration(run.pk, MORNING)
    run.refresh_from_db()
    assert run.result["normalization_mw"] == 130.48


def test_production_plausibility_uses_the_ceiling_on_each_observed_day(
    capacity_site: CapacitySite,
) -> None:
    configuration = capacity_site.plant.current_configuration
    assert configuration is not None
    before, after = (datetime(2026, 3, day, 10, tzinfo=UTC) for day in (1, 9))
    rows = [
        PreparedChange(start, start + HOUR, 120, "valid", "operator", False, None)
        for start in (before, after)
    ]
    assert capacity_warnings(configuration, rows) == [
        {"code": "energy_exceeds_capacity", "starts_at": before, "ends_at": before + HOUR}
    ]


def test_background_intervals_scale_by_the_panels_in_force_on_each_day(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    configuration = site.plant.current_configuration
    assert configuration is not None
    days = [datetime(2026, 3, day, 10, tzinfo=UTC) for day in (7, 8, 9)]
    snapshot = snapshot_for(site.system, days[0].date(), collected_at=MORNING)
    intervals = tuple(
        {"start": start.isoformat(), "end": (start + HOUR).isoformat(), "power_kw": 1}
        for start in days
    )
    power = power_intervals(
        snapshot, configuration, model_version=MODEL_VERSION, source_intervals=intervals
    )
    assert [interval.power_mw for interval in power] == [121.08, 130.48, 130.48]


def test_workspace_console_displays_the_current_row_panel_capacity(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    PlantConfiguration.objects.filter(pk=site.plant.current_configuration_id).update(
        dc_capacity_mw=115.5
    )
    operator, _ = verified_admin()
    url = reverse("admin:workspace_tenant", args=(site.system.tenant.pk,))
    response = operator.get(url)
    assert response.status_code == 200, response.content
    assert b"130.48" in response.content
