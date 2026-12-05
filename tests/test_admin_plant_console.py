import html
import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from django.apps import apps
from django.db.models import QuerySet
from django.test import Client
from django.utils import timezone

from pyracast.accounts.models import Tenant
from pyracast.forecasts.validation import validate_binding
from pyracast.plants.approval import approve_region, decide_review
from pyracast.plants.automation import set_calibration_automation
from pyracast.plants.capacity import Add, Row, Values, save_capacity
from pyracast.plants.models import (
    Plant,
    PlantCapacityRow,
    PlantConfiguration,
    PlantEvent,
    PlantSubmission,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.platform_admin.plants import PlantDetailsForm, SiteForm, save_plant_details
from pyracast.regions.models import (
    AuditAction,
    AuditEvent,
    LocationChangeStatus,
    Region,
    RegionLocationChangeRequest,
    RegionStatus,
)
from pyracast.regions.operations import request_location_change
from tests.support.api import verified_admin
from tests.support.domain import NOW, FakeAdapter, System, make_system
from tests.support.ob4 import SiteFree, site_free_approval
from tests.support.ob4 import site_free as site_free
from tests.support.plant_operations import make_plant, request_run

pytestmark = pytest.mark.django_db(transaction=True)

ROOT = Path(__file__).resolve().parents[1]


def test_review_refuses_a_capacity_change_made_after_the_declaration_was_shown(
    site_free: SiteFree,
) -> None:
    shown = site_free_approval(site_free.region)
    prefix = f"/api/tenants/{site_free.tenant.pk}/regions/{site_free.region.pk}/plants/"
    client = Client()
    client.force_login(site_free.member)
    saved = client.post(
        f"{prefix}{site_free.plant.pk}/capacity/",
        {
            "operation": "add",
            "revision": 1,
            "first_day": "2027-01-01",
            "dc_capacity_mw": 110,
            "export_limit_mw": 80,
        },
        content_type="application/json",
    )
    assert saved.status_code == 200, saved.content
    url = f"/admin/plants/{site_free.region.pk}/"
    refused = site_free.client.post(url, shown)
    assert refused.status_code == 400, refused.content
    site_free.region.refresh_from_db()
    assert site_free.region.status == RegionStatus.PENDING
    approved = site_free.client.post(url, site_free_approval(site_free.region))
    assert approved.status_code == 302, approved.content
    result = client.get(prefix).json()["results"][0]
    assert result["capacity"] == saved.json()["capacity"]


def test_console_add_and_preapproval_edit_record_the_platform_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 10, 5, 40, tzinfo=UTC))
    tenant = Tenant.objects.create(name="Console customer")
    client, operator = verified_admin()
    response = client.post(
        f"/admin/workspaces/{tenant.pk}/plants/new/",
        site_values(export_limit_mw="10", dc_capacity_mw="130,48"),
    )
    assert response.status_code == 302, response.content
    region = Region.objects.get(tenant=tenant)
    revisions = apps.get_model("plants", "PlantCapacity")._default_manager
    original = revisions.get(plant__region=region)
    assert (original.revision, original.origin, original.actor_id) == (1, "platform", operator.pk)
    assert PlantCapacityRow.objects.get(capacity=original).dc_capacity_mw == 130.48
    url = f"/admin/plants/{region.pk}/details/"
    saved = client.post(url, details(client, region, dc_capacity_mw="15"))
    assert saved.status_code == 302, saved.content
    current = revisions.get(plant__region=region, revision=2)
    assert (current.origin, current.actor_id) == ("platform", operator.pk)
    rows = apps.get_model("plants", "PlantCapacityRow")._default_manager
    assert rows.get(capacity=current).dc_capacity_mw == 15


def test_capacity_date_is_optional_on_add_and_required_on_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 9, 22, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    tenant = Tenant.objects.create(name="Console customer")
    client, _ = verified_admin()
    add_url = f"/admin/workspaces/{tenant.pk}/plants/new/"
    add_page = client.get(add_url)
    assert add_page.context["form"]["capacities_from"].label == "Applies from (optional)"
    assert add_page.context["form"].fields["capacities_from"].widget.attrs["max"] == "2026-12-10"
    assert client.post(add_url, site_values()).status_code == 302
    region = Region.objects.get(tenant=tenant)
    edit_url = f"/admin/plants/{region.pk}/details/"
    page = client.get(edit_url)
    assert page.context["form"]["capacities_from"].label == "Applies from"
    assert str(page.context["form"]["capacities_from"].value()) == "2026-12-10"
    refused = client.post(edit_url, details(client, region, capacities_from=""))
    assert refused.status_code == 400, refused.content
    assert b'href="#id_capacities_from"' in refused.content
    assert PlantCapacityRow.objects.filter(capacity__plant__region=region).count() == 1


def test_preapproval_edit_lists_later_rows_and_marks_a_duplicate_day_on_the_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system()
    plant = create_plant(
        system.member,
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Plant"),
        Values(100, 130),
    )
    planned = NOW.date() + timedelta(days=1)
    save_capacity(
        system.member,
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        1,
        Add(Row(0, planned, 110, 140)),
    )
    client, _ = verified_admin()
    url = f"/admin/plants/{system.region.pk}/details/"
    page = client.get(url)
    assert b"10 Nov 2026" in page.content
    assert b">Planned<" in page.content
    assert b">140<" in page.content
    refused = client.post(url, details(client, system.region, capacities_from=planned.isoformat()))
    assert refused.status_code == 400, refused.content
    assert b'href="#id_capacities_from"' in refused.content
    assert PlantCapacityRow.objects.filter(capacity__plant=plant).count() == 3


def test_console_technical_details_cannot_edit_capacity_after_approval() -> None:
    system, _ = approved_plant()
    client, _ = verified_admin()
    url = f"/admin/plants/{system.region.pk}/details/"
    page = client.get(url)
    assert page.status_code == 200, page.content
    assert b'name="dc_capacity_mw"' not in page.content
    assert b'name="export_limit_mw"' not in page.content
    assert b'name="capacities_from"' not in page.content
    before = list(PlantCapacityRow.objects.filter(capacity__plant__region=system.region).values())
    response = client.post(
        url, details(client, system.region, name="Injected", dc_capacity_mw="140")
    )
    assert response.status_code == 400, response.content
    assert (
        list(PlantCapacityRow.objects.filter(capacity__plant__region=system.region).values())
        == before
    )
    assert Plant.objects.get(region=system.region).name != "Injected"


def test_pending_plant_edit_shows_the_declaration_and_first_capacity_row(
    site_free: SiteFree,
) -> None:
    path = f"/admin/plants/{site_free.region.pk}/"
    assert f'href="{path}details/"'.encode() in site_free.client.get(path).content
    page = site_free.client.get(f"{path}details/")
    assert page.status_code == 200, page.content
    fields = page.context["form"].fields
    assert {
        "production_start",
        "eic",
        "dc_capacity_mw",
        "export_limit_mw",
        "capacities_from",
    } <= fields.keys()
    assert fields["capacities_from"].label == "These values apply from"
    assert {"timezone", "surface_tilt_degrees", "surface_azimuth_degrees"}.isdisjoint(fields)
    assert "unknown" not in dict(fields["mounting_type"].choices)


@pytest.mark.parametrize("suspended", [False, True])
def test_platform_cannot_edit_the_declaration_after_first_approval(suspended: bool) -> None:
    system, plant = approved_plant()
    client, _ = verified_admin()
    if suspended:
        decide_review(system.admin, system.region.pk, "suspend", reason="Pause review")
    path = f"/admin/plants/{system.region.pk}/"
    page = client.get(path)
    assert page.status_code == 200, page.content
    assert f'href="{path}details/"'.encode() not in page.content

    refused = client.post(f"{path}details/", site_values(name="Unexpected edit"))
    assert refused.status_code in (400, 404), refused.content
    plant.refresh_from_db()
    assert plant.name != "Unexpected edit"


def test_preapproval_edit_can_move_production_and_first_capacity_earlier_together(
    site_free: SiteFree,
) -> None:
    path = f"/admin/plants/{site_free.region.pk}/details/"
    saved = site_free.client.post(
        path,
        details(
            site_free.client,
            site_free.region,
            latitude=str(site_free.region.latitude),
            longitude=str(site_free.region.longitude),
            mounting_type="tracking",
            production_start="2026-03-01",
            capacities_from="2026-03-08",
        ),
    )

    assert saved.status_code == 302, saved.content
    submission = PlantSubmission.objects.values("production_start").get(plant=site_free.plant)
    assert submission["production_start"] == date(2026, 3, 1)
    row = PlantCapacityRow.objects.filter(capacity__plant=site_free.plant).latest(
        "capacity__revision"
    )
    assert row.first_day == date(2026, 3, 8)


def test_console_add_asks_for_production_start_and_the_mounting_without_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 9, 22, tzinfo=UTC))
    tenant = Tenant.objects.create(name="Console customer")
    client, _ = verified_admin()
    path = f"/admin/workspaces/{tenant.pk}/plants/new/"
    page = client.get(path)
    form = page.context["form"]
    fields = form.fields
    assert {
        "inverter_capacity_mw",
        "measurement_basis",
        "timezone",
        "surface_tilt_degrees",
        "surface_azimuth_degrees",
    }.isdisjoint(fields)
    assert form["mounting_type"].value() in (None, "")
    assert dict(fields["mounting_type"].choices)[""]
    assert fields["capacities_from"].label == "These values apply from (optional)"
    assert fields["eic"].label == "EIC code (optional)"
    for field in ("production_start", "capacities_from"):
        assert fields[field].widget.attrs["max"] == "2026-12-10"

    saved = client.post(
        path,
        {
            "name": "Istanbul plant",
            "latitude": "41.0082",
            "longitude": "28.9784",
            "mounting_type": "fixed",
            "production_start": "2026-06-01",
            "capacities_from": "2026-09-01",
            "dc_capacity_mw": "100",
            "export_limit_mw": "80",
        },
        follow=True,
    )
    region = Region.objects.get(tenant=tenant)
    assert saved.redirect_chain == [(f"/admin/plants/{region.pk}/", 302)]
    assert b"Plant Istanbul plant created." in saved.content
    assert PlantCapacityRow.objects.get(capacity__plant__region=region).first_day == date(
        2026, 9, 1
    )


@pytest.mark.parametrize("with_site", [False, True])
def test_fixed_panels_show_forecast_availability_before_approval(with_site: bool) -> None:
    system = make_system()
    if not with_site:
        system.binding.delete()
    create_plant(
        system.member,
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Fixed plant", mounting_type="fixed"),
        Values(80, 100),
    )
    client, _ = verified_admin()
    page = client.get(f"/admin/plants/{system.region.pk}/")

    notice = b"Forecasts are not yet available for fixed panels."
    button = b'value="approve"'
    assert notice in page.content
    assert page.content.index(notice) < page.content.index(button)


def test_location_requests_follow_the_plant_section_and_show_coordinates_only() -> None:
    system, _ = approved_plant()
    client, _ = verified_admin()
    request_location_change(
        system.member,
        system.region.pk,
        system.tenant.pk,
        expected_revision=system.region.revision,
        latitude=39.9334,
        longitude=32.8597,
        timezone="Europe/Istanbul",
    )
    page = client.get(f"/admin/plants/{system.region.pk}/")

    headings = (b'id="details-title"', b'id="location-title"', "Plant schedule (KGÜP)".encode())
    positions = [page.content.index(heading) for heading in headings]
    assert positions == sorted(positions)
    assert b"Requested time zone" not in page.content


def test_epias_form_prefills_the_declared_eic(site_free: SiteFree) -> None:
    client = Client()
    client.force_login(site_free.member)
    path = (
        f"/api/tenants/{site_free.tenant.pk}/regions/{site_free.region.pk}/"
        f"plants/{site_free.plant.pk}/"
    )
    eic = "48W0000000001234"
    saved = client.put(
        path,
        {
            "name": site_free.plant.name,
            "expected_revision": site_free.plant.parameters_revision,
            "mounting_type": "tracking",
            "production_start": "2025-10-23",
            "eic": eic,
        },
        content_type="application/json",
    )
    assert saved.status_code == 200, saved.content
    approved = site_free.client.post(
        f"/admin/plants/{site_free.region.pk}/", site_free_approval(site_free.region), follow=True
    )
    assert approved.context["epias_form"]["expected_eic"].value() == eic


def site_values(**changes: str) -> dict[str, str]:
    return {
        "name": "Console solar",
        "latitude": "41.0082",
        "longitude": "28.9784",
        "timezone": "Europe/Istanbul",
        "dc_capacity_mw": "12.5",
        "inverter_capacity_mw": "10",
        "export_limit_mw": "10",
        "measurement_basis": "net_export",
        "mounting_type": "fixed",
        "surface_tilt_degrees": "25",
        "surface_azimuth_degrees": "180",
        **changes,
    }


def test_adding_a_plant_lands_on_its_page_and_confirms_creation() -> None:
    tenant = Tenant.objects.create(name="Console customer")
    client, operator = verified_admin()
    url = f"/admin/workspaces/{tenant.pk}/plants/new/"
    page = client.get(url).content.decode()
    assert 'name="timezone" value="Europe/Istanbul"' in page
    assert '<datalist id="timezone-options">' in page
    assert '<option value="Europe/Istanbul">' in page
    for hook in ("data-coordinate-pair", "data-mounting", "data-fixed-mounting"):
        assert hook in page
    assert re.search(r"<p [^>]*data-coordinate-hint hidden>[^<]*41\.0082, 28\.9784", page)
    response = client.post(url, site_values())
    region = Region.objects.get(tenant=tenant)
    assert response.status_code == 302
    assert response["Location"] == f"/admin/plants/{region.pk}/"
    assert (region.name, region.latitude, region.longitude, region.status) == (
        "Console solar",
        41.0082,
        28.9784,
        RegionStatus.PENDING,
    )
    submission = PlantSubmission.objects.get(plant__region=region)
    capacity = PlantCapacityRow.objects.get(capacity__plant__region=region)
    assert (
        capacity.dc_capacity_mw,
        submission.inverter_capacity_mw,
        capacity.export_limit_mw,
        submission.mounting_type,
        submission.surface_tilt_degrees,
        submission.surface_azimuth_degrees,
        submission.submitted_by,
    ) == (12.5, 10, 10, "fixed", 25, 180, operator)
    html = client.get(response["Location"]).content.decode()
    assert ">Plant Console solar created.</p>" in html
    assert f'href="/admin/plants/{region.pk}/details/"' in html
    assert f'href="/admin/workspaces/{tenant.pk}/"' in html


@pytest.mark.parametrize(
    ("changes", "field", "message"),
    [
        ({"latitude": "91"}, "latitude", "Ensure this value is less than or equal to 90."),
        ({"dc_capacity_mw": "0"}, "dc_capacity_mw", "Enter a value above 0."),
        ({"dc_capacity_mw": ""}, "dc_capacity_mw", "Enter a value above 0."),
        ({"export_limit_mw": ""}, "export_limit_mw", "Enter a value above 0."),
        (
            {"surface_azimuth_degrees": "360"},
            "surface_azimuth_degrees",
            "Enter a panel azimuth of at least 0° and less than 360°.",
        ),
        (
            {"mounting_type": "tracking"},
            "mounting_type",
            "Enter panel angles only for fixed mounting.",
        ),
        ({"timezone": "Mars/Base"}, "timezone", "Choose a time zone."),
    ],
)
def test_plant_values_are_judged_by_the_site_input_and_the_operation(
    changes: dict[str, str], field: str, message: str
) -> None:
    tenant = Tenant.objects.create(name="Console customer")
    client, _ = verified_admin()
    response = client.post(f"/admin/workspaces/{tenant.pk}/plants/new/", site_values(**changes))
    assert response.status_code == 400
    html = response.content.decode()
    assert message in html
    assert f'href="#id_{field}"' in html
    assert 'value="Console solar"' in html
    assert not Region.objects.exists()


NOT_A_NUMBER = "A valid number is required."

# The single-value table the web's model spec (web/tests/site-forms-model.spec.ts) reads too.
COORDINATE_VALUES: list[dict[str, Any]] = json.loads(
    (ROOT / "web" / "tests" / "support" / "coordinate-values.json").read_text(encoding="utf-8")
)


def console_refusal(axis: str, reason: str) -> str:
    bound = 90 if axis == "latitude" else 180
    return {
        "empty": "This field is required.",
        "not-a-number": NOT_A_NUMBER,
        "above-range": f"Ensure this value is less than or equal to {bound}.",
        "below-range": f"Ensure this value is greater than or equal to -{bound}.",
    }[reason]


ACCEPTED_COORDINATES = [
    (row["axis"], row["text"], row["value"]) for row in COORDINATE_VALUES if "value" in row
]
REFUSED_COORDINATES = [
    (row["axis"], row["text"], console_refusal(row["axis"], row["reason"]))
    for row in COORDINATE_VALUES
    if "reason" in row
]


@pytest.mark.parametrize(("axis", "text", "value"), ACCEPTED_COORDINATES)
def test_a_console_coordinate_with_one_decimal_comma_or_point_is_that_number(
    axis: str, text: str, value: float
) -> None:
    form = SiteForm(data=site_values(**{axis: text}))
    assert form.is_valid(), form.errors
    assert form.site.location()[axis] == value


@pytest.mark.parametrize(("axis", "text", "message"), REFUSED_COORDINATES)
def test_a_console_coordinate_that_is_not_one_plain_number_in_range_is_refused(
    axis: str, text: str, message: str
) -> None:
    form = SiteForm(data=site_values(**{axis: text}))
    assert not form.is_valid()
    assert form.errors[axis] == [message]


def test_coordinates_with_decimal_commas_are_saved_as_numbers_on_both_console_forms() -> None:
    tenant = Tenant.objects.create(name="Console customer")
    client, _ = verified_admin()
    page = client.get(f"/admin/workspaces/{tenant.pk}/plants/new/").content.decode()
    for name in ("latitude", "longitude"):
        field = re.search(rf'<input [^>]*name="{name}"[^>]*>', page)
        assert field is not None
        assert "inputmode" not in field.group(0)
    assert re.search(r'<input [^>]*name="dc_capacity_mw"[^>]*inputmode="decimal"', page)
    created = client.post(
        f"/admin/workspaces/{tenant.pk}/plants/new/",
        site_values(latitude="41,0082", longitude="28,9784"),
    )
    assert created.status_code == 302
    region = Region.objects.get(tenant=tenant)
    assert (region.latitude, region.longitude) == (41.0082, 28.9784)
    corrected = client.post(
        f"/admin/plants/{region.pk}/details/",
        details(
            client,
            region,
            name="Console solar",
            latitude="40,5",
            longitude="-29,25",
            dc_capacity_mw="12.5",
        ),
    )
    assert corrected.status_code == 302
    region.refresh_from_db()
    assert (region.latitude, region.longitude) == (40.5, -29.25)


def test_a_second_plant_at_the_same_location_is_refused_in_the_form() -> None:
    tenant = Tenant.objects.create(name="Console customer")
    client, _ = verified_admin()
    url = f"/admin/workspaces/{tenant.pk}/plants/new/"
    assert client.post(url, site_values()).status_code == 302
    again = client.post(url, site_values(name="Second plant"))
    assert again.status_code == 400
    assert "This workspace already has a plant at this location." in again.content.decode()
    assert Region.objects.count() == 1


def approved_plant() -> tuple[System, Plant]:
    system = make_system(approved=True)
    plant = create_plant(
        system.member,
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Plant"),
        Values(100, 130),
    )
    return system, plant


def details(client: Client, region: Region, **changes: str) -> dict[str, str]:
    response = client.get(f"/admin/plants/{region.pk}/details/")
    page = response.content.decode()
    version = re.search(r'name="expected_version" value="([0-9a-f]+)"', page)
    assert version is not None
    return {
        "name": "Plant",
        "latitude": "40",
        "longitude": "29",
        "timezone": "Europe/Istanbul",
        **(
            {
                "dc_capacity_mw": "130",
                "export_limit_mw": "100",
                "capacities_from": str(response.context["form"]["capacities_from"].value()),
            }
            if 'name="dc_capacity_mw"' in page
            else {}
        ),
        "inverter_capacity_mw": "",
        "measurement_basis": "net_export",
        "mounting_type": "unknown",
        "surface_tilt_degrees": "",
        "surface_azimuth_degrees": "",
        "reason": "",
        "expected_version": version.group(1),
        **changes,
    }


@pytest.mark.parametrize(
    ("language", "warning"),
    [
        ("en", "Changed technical details of an approved plant are saved as a new revision."),
        (
            "tr",
            "Onayl\u0131 bir santralin değişen teknik bilgileri "
            "yeni bir revizyon olarak kaydedilir.",
        ),
    ],
)
def test_details_explain_that_technical_changes_create_a_revision(
    language: str, warning: str
) -> None:
    system, _ = approved_plant()
    client, _ = verified_admin()
    response = client.get(
        f"/admin/plants/{system.region.pk}/details/", headers={"Accept-Language": language}
    )
    assert response.status_code == 200
    assert f"<li>{warning}</li>" in response.content.decode()


def test_console_details_save_keeps_the_calibration_schedule_and_supersedes_the_open_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    enabled = set_calibration_automation(
        system.admin, system.tenant.pk, system.region.pk, plant.pk, enabled=True
    )
    pending = request_run(system, plant)
    client, _ = verified_admin()
    url = f"/admin/plants/{system.region.pk}/details/"

    response = client.post(url, details(client, system.region, inverter_capacity_mw="140"))

    assert response.status_code == 302, response.content
    plant.refresh_from_db()
    assert plant.current_configuration_id != pending.configuration_id
    assert plant.automatic_calibration_enabled
    assert plant.automatic_calibration_enabled_by_id == enabled.automatic_calibration_enabled_by_id
    assert plant.next_calibration_check_at == enabled.next_calibration_check_at
    pending.refresh_from_db()
    assert pending.status == "superseded"
    event = PlantEvent.objects.get(
        plant=plant, action="calibration_completed", details__calibration_id=pending.pk
    )
    assert event.details["reason"] == "configuration_changed"
    assert not PlantEvent.objects.filter(
        plant=plant, action="calibration_automation_disabled"
    ).exists()


def test_details_of_an_approved_plant_are_saved_as_a_new_configuration() -> None:
    system, plant = approved_plant()
    client, operator = verified_admin()
    url = f"/admin/plants/{system.region.pk}/details/"
    page = client.get(url).content.decode()
    assert 'name="inverter_capacity_mw"' in page
    assert "Saving a changed location starts a new review" in page
    response = client.post(url, details(client, system.region, inverter_capacity_mw="140"))
    assert response.status_code == 302
    assert response["Location"] == f"/admin/plants/{system.region.pk}/"
    configuration = Plant.objects.get(pk=plant.pk).current_configuration
    assert configuration is not None
    assert (
        configuration.revision,
        configuration.inverter_capacity_mw,
        configuration.created_by,
    ) == (
        2,
        140,
        operator,
    )
    assert Region.objects.get(pk=system.region.pk).status == RegionStatus.APPROVED
    assert "Plant saved." in client.get(response["Location"]).content.decode()
    unchanged = client.post(url, details(client, system.region, inverter_capacity_mw="140"))
    assert unchanged.status_code == 302
    assert "Nothing changed." in client.get(unchanged["Location"]).content.decode()
    assert PlantConfiguration.objects.filter(plant=plant).count() == 2


def test_details_shown_at_full_precision_are_saved_back_without_a_new_revision() -> None:
    system = make_system(approved=True)
    plant = create_plant(
        system.member,
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Plant", inverter_capacity_mw=1.2345678901234567),
        Values(100, 130),
    )
    client, _ = verified_admin()
    url = f"/admin/plants/{system.region.pk}/details/"
    shown = re.search(
        r'name="inverter_capacity_mw" value="([^"]+)"', client.get(url).content.decode()
    )
    assert shown is not None
    assert float(shown.group(1)) == 1.2345678901234567
    unchanged = client.post(
        url, details(client, system.region, inverter_capacity_mw=shown.group(1))
    )
    assert unchanged.status_code == 302
    assert "Nothing changed." in client.get(unchanged["Location"]).content.decode()
    assert PlantConfiguration.objects.get(plant=plant).revision == 1


def shown_form(page: str) -> dict[str, str]:
    """What a browser posts from the details page's untouched form."""
    fields = {
        name: html.unescape(value)
        for name, value in re.findall(r'<input [^>]*name="([^"]+)"[^>]*value="([^"]*)"', page)
    }
    for name, options in re.findall(r'<select name="([^"]+)"[^>]*>(.*?)</select>', page, re.S):
        selected = re.search(r'<option value="([^"]*)" selected>', options)
        assert selected is not None
        fields[name] = selected.group(1)
    return {**fields, "reason": ""}


# Python writes the smaller of these floats with an exponent, which the form's number rule refuses.
@pytest.mark.parametrize(
    "values",
    [
        {"latitude": "41.0082", "longitude": "-28.9784", "dc_capacity_mw": "130"},
        {"latitude": "0", "longitude": "-29", "surface_tilt_degrees": "0"},
        {"latitude": "0.00005", "longitude": "-0.00001", "dc_capacity_mw": "0.00005"},
        {"latitude": "-0.000001", "longitude": "0.0001", "inverter_capacity_mw": "0.00002"},
        {"export_limit_mw": "0.00003", "surface_tilt_degrees": "0.00004"},
        {"surface_azimuth_degrees": "0.00006"},
    ],
)
def test_details_are_shown_as_plain_numbers_and_saved_back_unchanged(
    values: dict[str, str],
) -> None:
    tenant = Tenant.objects.create(name="Console customer")
    client, _ = verified_admin()
    created = client.post(f"/admin/workspaces/{tenant.pk}/plants/new/", site_values(**values))
    assert created.status_code == 302
    region = Region.objects.get(tenant=tenant)
    stored = (region.latitude, region.longitude, region.revision)
    url = f"/admin/plants/{region.pk}/details/"
    form = shown_form(client.get(url).content.decode())
    assert {name: form[name] for name in values} == values
    unchanged = client.post(url, form)
    assert unchanged.status_code == 302
    assert "Nothing changed." in client.get(unchanged["Location"]).content.decode()
    region.refresh_from_db()
    assert (region.latitude, region.longitude, region.revision) == stored


def test_a_location_correction_returns_the_plant_to_review_with_both_audit_events() -> None:
    system, plant = approved_plant()
    client, operator = verified_admin()
    url = f"/admin/plants/{system.region.pk}/details/"
    response = client.post(
        url,
        details(
            client,
            system.region,
            name="Renamed plant",
            latitude="40.5",
            reason="Surveyed coordinates",
        ),
    )
    assert response.status_code == 302
    region = Region.objects.get(pk=system.region.pk)
    assert (region.latitude, region.revision, region.status, region.name) == (
        40.5,
        system.region.revision + 1,
        RegionStatus.PENDING,
        "Renamed plant",
    )
    change = RegionLocationChangeRequest.objects.get()
    assert (change.status, change.requested_by, change.reviewed_by, change.reason) == (
        LocationChangeStatus.APPROVED,
        operator,
        operator,
        "Surveyed coordinates",
    )
    assert set(
        AuditEvent.objects.filter(region=region, actor=operator).values_list("action", flat=True)
    ) >= {AuditAction.LOCATION_CHANGE_REQUESTED, AuditAction.LOCATION_CHANGE_APPROVED}
    assert PlantConfiguration.objects.get(plant=plant).revision == 1
    html = client.get(response["Location"]).content.decode()
    assert "Location saved. Plant in review." in html

    edited = client.post(
        url,
        details(client, region, name="Renamed plant", latitude="40.5", inverter_capacity_mw="150"),
    )
    assert edited.status_code == 302
    submission = PlantSubmission.objects.get(plant=plant)
    assert (submission.inverter_capacity_mw, submission.base_configuration_id) == (
        150,
        plant.current_configuration_id,
    )
    assert PlantConfiguration.objects.get(plant=plant).revision == 1


def test_a_waiting_location_request_blocks_a_correction_and_is_linked() -> None:
    system, _ = approved_plant()
    request_location_change(
        system.member,
        system.region.pk,
        system.tenant.pk,
        expected_revision=system.region.revision,
        latitude=41,
        longitude=29,
        timezone="UTC",
    )
    client, _ = verified_admin()
    url = f"/admin/plants/{system.region.pk}/details/"
    link = f'href="/admin/plants/{system.region.pk}/#location-title"'
    page = client.get(url).content.decode()
    assert "A location change request is waiting for review." in page
    assert link in page
    refused = client.post(url, details(client, system.region, latitude="40.5"))
    assert refused.status_code == 400
    assert "Approve or reject it before correcting the location." in refused.content.decode()
    assert link in refused.content.decode()
    region = Region.objects.get(pk=system.region.pk)
    assert (region.latitude, region.status) == (40, RegionStatus.APPROVED)
    assert RegionLocationChangeRequest.objects.get().status == LocationChangeStatus.PENDING


def test_a_refused_location_correction_saves_none_of_the_changed_details() -> None:
    system, plant = approved_plant()
    Region.objects.create(
        tenant=system.tenant, name="Neighbour", latitude=40.5, longitude=29, timezone="UTC"
    )
    client, _ = verified_admin()
    url = f"/admin/plants/{system.region.pk}/details/"
    opened = details(
        client, system.region, name="Renamed plant", latitude="40.5", inverter_capacity_mw="140"
    )
    refused = client.post(url, opened)
    assert refused.status_code == 400
    assert "This workspace already has a plant at this location." in refused.content.decode()
    version = f'name="expected_version" value="{opened["expected_version"]}"'
    assert version in refused.content.decode()
    region = Region.objects.get(pk=system.region.pk)
    assert (region.name, region.latitude, region.revision, region.status) == (
        system.region.name,
        40,
        system.region.revision,
        RegionStatus.APPROVED,
    )
    assert Plant.objects.get(pk=plant.pk).name == "Plant"
    configuration = PlantConfiguration.objects.get(plant=plant)
    assert (configuration.revision, configuration.inverter_capacity_mw) == (1, None)
    assert not RegionLocationChangeRequest.objects.exists()
    assert not AuditEvent.objects.filter(
        region=region, action=AuditAction.LOCATION_CHANGE_REQUESTED
    ).exists()


def test_a_stale_details_page_asks_for_a_reload_and_a_plant_in_review_updates_its_submission() -> (
    None
):
    system = make_system()
    plant = create_plant(
        system.member,
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Plant"),
        Values(5, 5),
    )
    client, _ = verified_admin()
    url = f"/admin/plants/{system.region.pk}/details/"
    stale = client.post(url, {**details(client, system.region), "expected_version": "0" * 64})
    assert stale.status_code == 400
    assert "This plant changed after you opened this page." in stale.content.decode()
    assert f'href="{url}"' in stale.content.decode()
    saved = client.post(
        url,
        details(
            client,
            system.region,
            dc_capacity_mw="7",
            export_limit_mw="5",
            mounting_type="fixed",
            surface_tilt_degrees="30",
            surface_azimuth_degrees="170",
        ),
    )
    assert saved.status_code == 302
    submission = PlantSubmission.objects.get(plant=plant)
    assert (
        PlantCapacityRow.objects.get(capacity__plant=plant, capacity__revision=2).dc_capacity_mw,
        submission.surface_tilt_degrees,
        submission.surface_azimuth_degrees,
    ) == (
        7,
        30,
        170,
    )
    assert not PlantConfiguration.objects.filter(plant=plant).exists()
    invalid = client.post(url, details(client, system.region, latitude="-91"))
    assert invalid.status_code == 400
    assert "Ensure this value is greater than or equal to -90." in invalid.content.decode()
    empty = Region.objects.create(
        tenant=system.tenant, name="Empty", latitude=1, longitude=1, timezone="UTC"
    )
    assert client.get(f"/admin/plants/{empty.pk}/details/").status_code == 404


def trash_while_the_save_waits(monkeypatch: pytest.MonkeyPatch, region: Region) -> None:
    tenants = Tenant.objects

    class TrashedWhileWaiting:
        @staticmethod
        def select_for_update() -> QuerySet[Tenant]:
            Region.objects.filter(pk=region.pk).update(deleted_at=timezone.now())
            return tenants.select_for_update()

    monkeypatch.setattr(
        "pyracast.platform_admin.plants.Tenant",
        SimpleNamespace(objects=TrashedWhileWaiting, DoesNotExist=Tenant.DoesNotExist),
    )


def test_a_details_save_does_not_find_a_location_moved_to_the_trash_while_it_waited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = approved_plant()
    client, operator = verified_admin()
    form = PlantDetailsForm(details(client, system.region), capacity_editable=False)
    assert form.is_valid(), form.errors
    trash_while_the_save_waits(monkeypatch, system.region)
    with pytest.raises(Region.DoesNotExist):
        save_plant_details(operator, system.region.pk, form)


def test_a_details_page_saved_after_its_location_moved_to_the_trash_answers_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = approved_plant()
    client, _ = verified_admin()
    opened = details(client, system.region, inverter_capacity_mw="140")
    trash_while_the_save_waits(monkeypatch, system.region)

    response = client.post(f"/admin/plants/{system.region.pk}/details/", opened)

    assert response.status_code == 404
    configuration = PlantConfiguration.objects.get(plant=plant)
    assert (configuration.revision, configuration.inverter_capacity_mw) == (1, None)


def test_a_details_page_saved_after_its_workspace_was_removed_answers_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = approved_plant()
    client, _ = verified_admin()
    opened = details(client, system.region, inverter_capacity_mw="140")
    tenants = Tenant.objects

    class RemovedWhileWaiting:
        @staticmethod
        def select_for_update() -> QuerySet[Tenant]:
            return tenants.select_for_update().exclude(pk=system.tenant.pk)

    monkeypatch.setattr(
        "pyracast.platform_admin.plants.Tenant",
        SimpleNamespace(objects=RemovedWhileWaiting, DoesNotExist=Tenant.DoesNotExist),
    )

    response = client.post(f"/admin/plants/{system.region.pk}/details/", opened)

    assert response.status_code == 404
    configuration = PlantConfiguration.objects.get(plant=plant)
    assert (configuration.revision, configuration.inverter_capacity_mw) == (1, None)


def test_a_details_page_opened_before_an_approval_cannot_save_onto_the_approved_plant() -> None:
    system = make_system()
    plant = create_plant(
        system.member,
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Plant"),
        Values(100, 130),
    )
    client, _ = verified_admin()
    opened = details(client, system.region, inverter_capacity_mw="140")
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)
    approve_region(system.admin, system.region.pk, system.binding.pk, NOW)

    refused = client.post(f"/admin/plants/{system.region.pk}/details/", opened)

    assert refused.status_code == 400
    assert "This plant changed after you opened this page." in refused.content.decode()
    configuration = PlantConfiguration.objects.get(plant=plant)
    assert (configuration.revision, configuration.inverter_capacity_mw) == (1, None)


BLOCKED_FOR_OPERATOR = "Approve the suspended plant again before changing its technical details."


def test_a_blocked_details_save_tells_the_operator_what_to_do_and_saves_nothing() -> None:
    system, plant = approved_plant()
    decide_review(system.admin, system.region.pk, "suspend", reason="Paused by support.")
    client, _ = verified_admin()
    url = f"/admin/plants/{system.region.pk}/details/"
    response = client.post(
        url, details(client, system.region, inverter_capacity_mw="140", latitude="40.5")
    )
    assert response.status_code == 400
    page = response.content.decode()
    assert BLOCKED_FOR_OPERATOR in page
    assert "Contact Pyracast support" not in page
    region = Region.objects.get(pk=system.region.pk)
    assert (region.status, region.latitude) == (RegionStatus.SUSPENDED, 40)
    assert Plant.objects.get(pk=plant.pk).current_configuration_id == plant.current_configuration_id


def test_a_location_correction_of_a_suspended_plant_returns_it_to_review() -> None:
    system, _plant = approved_plant()
    decide_review(system.admin, system.region.pk, "suspend", reason="Paused by support.")
    client, _ = verified_admin()
    url = f"/admin/plants/{system.region.pk}/details/"
    response = client.post(url, details(client, system.region, latitude="40.5"))
    assert response.status_code == 302
    region = Region.objects.get(pk=system.region.pk)
    assert (region.status, region.latitude, region.approved_binding_id) == (
        RegionStatus.PENDING,
        40.5,
        None,
    )
