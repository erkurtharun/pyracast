import hashlib
import json
import re
from datetime import date
from decimal import Decimal
from functools import cache
from typing import TYPE_CHECKING, Any, ClassVar, cast

from django import forms
from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_http_methods
from rest_framework import serializers

from pyracast.accounts.authorization import require_platform_admin
from pyracast.accounts.models import Tenant
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.plants.capacity import (
    CAPACITY_FIELDS,
    POSITIVE_CAPACITY,
    Correct,
    Row,
    in_force,
    local_day,
    plant_capacity,
    row_state,
    with_latest_capacity,
)
from pyracast.plants.models import (
    CONFIGURATION_PARAMETERS,
    MeasurementBasis,
    MountingType,
    Plant,
)
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import declaration, declared_parameters
from pyracast.plants.site_api import PlantDetailsInput, SiteInput
from pyracast.plants.sites import submit_site
from pyracast.platform_admin.forms import add_refusal, form_data, form_page, submitted
from pyracast.regions.models import LocationChangeStatus, Region, RegionLocationChangeRequest
from pyracast.regions.operations import available_zones, canonical_coordinate, correct_location

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise

    from pyracast.platform_admin.site import PlatformAdminSite

SITE_FIELDS = frozenset(SiteInput().fields)


@cache
def timezone_options() -> tuple[str, ...]:
    return tuple(sorted(available_zones()))


# The web's coordinateValue in site-location.ts parses coordinates the same way.
PLANT_NUMBER = re.compile(r"-?(?:0|[1-9]\d*)(?:[.,]\d+)?", re.ASCII)
DEFAULT_ZONE = "Europe/Istanbul"


class PlantNumberField(forms.Field):
    default_error_messages: ClassVar[dict[str, StrOrPromise]] = {
        "invalid": serializers.FloatField.default_error_messages["invalid"]
    }

    def to_python(self, value: Any) -> float | None:
        if value in self.empty_values:
            return None
        text = str(value).strip()
        if not PLANT_NUMBER.fullmatch(text):
            raise ValidationError(self.error_messages["invalid"], code="invalid")
        return float(text.replace(",", "."))


def _number(
    label: StrOrPromise,
    *,
    required: bool = True,
    help_text: StrOrPromise = "",
    capacity: bool = False,
) -> PlantNumberField:
    return PlantNumberField(
        label=label,
        required=required,
        help_text=help_text,
        error_messages=dict.fromkeys(("required", "invalid"), POSITIVE_CAPACITY)
        if capacity
        else None,
        widget=forms.TextInput(attrs={"inputmode": "decimal", "autocomplete": "off"}),
    )


def _text(value: object) -> str:
    if value is None:
        return ""
    text = str(value)
    if not isinstance(value, float):
        return text
    # The form's number rule refuses an exponent, which str() writes below 1e-4 and from 1e16.
    if "e" in text:
        text = format(Decimal(text), "f")
    return text.removesuffix(".0")


class SiteForm(forms.Form):
    name = forms.CharField(label=gettext_lazy("Plant name"))
    latitude = PlantNumberField(
        label=gettext_lazy("Latitude (°)"),
        widget=forms.TextInput(
            attrs={
                "autocomplete": "off",
                "placeholder": "41.0082",
                "data-coordinate-pair": "longitude",
            }
        ),
    )
    longitude = PlantNumberField(
        label=gettext_lazy("Longitude (°)"),
        widget=forms.TextInput(attrs={"autocomplete": "off", "placeholder": "28.9784"}),
    )
    timezone = forms.CharField(
        label=gettext_lazy("Time zone"),
        help_text=gettext_lazy("IANA name, for example Europe/Istanbul."),
        widget=forms.TextInput(
            attrs={"list": "timezone-options", "autocomplete": "off", "spellcheck": "false"}
        ),
    )
    dc_capacity_mw = _number(gettext_lazy("Panel capacity (MWp)"), capacity=True)
    inverter_capacity_mw = _number(
        gettext_lazy("Inverter capacity (MW AC, optional)"), required=False
    )
    export_limit_mw = _number(gettext_lazy("Grid export limit (MW)"), capacity=True)
    capacities_from = forms.DateField(
        label=gettext_lazy("Applies from (optional)"),
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    measurement_basis = forms.ChoiceField(
        label=gettext_lazy("Meter point"), choices=MeasurementBasis.choices
    )
    mounting_type = forms.ChoiceField(
        label=gettext_lazy("Mounting"),
        choices=MountingType.choices,
        widget=forms.Select(attrs={"data-mounting": ""}),
    )
    surface_tilt_degrees = _number(gettext_lazy("Panel tilt (°, optional)"), required=False)
    surface_azimuth_degrees = _number(
        gettext_lazy("Panel azimuth (°, optional)"),
        required=False,
        help_text=gettext_lazy("Clockwise from north; south is 180."),
    )
    site: SiteInput | PlantDetailsInput

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        input_class = SiteInput if "dc_capacity_mw" in self.fields else PlantDetailsInput
        site = input_class(
            data={
                name: value
                for name, value in data.items()
                if name in SITE_FIELDS and value not in (None, "")
            }
        )
        if site.is_valid():
            self.site = site
        else:
            for name, errors in site.errors.items():
                field = name if name in self.fields else None
                if field not in self.errors:
                    self.add_error(field, errors)
        return data


class PlantDetailsForm(SiteForm):
    reason = forms.CharField(
        required=False,
        label=gettext_lazy("Reason for a location correction (optional)"),
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    expected_version = forms.CharField(widget=forms.HiddenInput)

    def __init__(self, *args: Any, capacity_editable: bool, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if capacity_editable:
            day = self.fields["capacities_from"]
            day.required = True
            day.label = gettext_lazy("Applies from")
        else:
            for name in CAPACITY_FIELDS:
                self.fields.pop(name)


def plant_details(
    region: Region,
    plant: Plant,
    capacity: tuple[int, tuple[Row, ...]] | None,
) -> dict[str, Any]:
    record = declaration(plant)
    rows = capacity[1] if capacity is not None else ()
    first_row = rows[0] if rows and plant.current_configuration_id is None else None
    return {
        "name": plant.name,
        "latitude": region.latitude,
        "longitude": region.longitude,
        "timezone": region.timezone,
        "capacity_revision": capacity[0] if capacity is not None else None,
        **(
            {
                "dc_capacity_mw": first_row.dc_capacity_mw,
                "export_limit_mw": first_row.export_limit_mw,
                "capacities_from": first_row.first_day,
            }
            if first_row is not None
            else {}
        ),
        **{name: getattr(record, name) if record else None for name in CONFIGURATION_PARAMETERS},
    }


def details_version(region: Region, details: dict[str, Any]) -> str:
    state = json.dumps([region.revision, region.status, details], sort_keys=True, default=str)
    return hashlib.sha256(state.encode()).hexdigest()


def save_plant_details(
    actor: User,
    region_id: int,
    form: PlantDetailsForm,
) -> tuple[bool, bool] | None:
    require_platform_admin(actor)
    with transaction.atomic():
        tenant_id = Region.objects.active().values_list("tenant_id", flat=True).get(pk=region_id)
        Tenant.objects.select_for_update().get(pk=tenant_id)
        region = Region.objects.active().select_for_update().get(pk=region_id)
        plant = with_latest_capacity(
            Plant.objects.select_for_update(of=("self",)).select_related(
                "current_configuration", "submission"
            )
        ).get(region=region)
        capacity = plant_capacity(plant)
        expected = form["expected_version"].data
        if expected and expected != details_version(region, plant_details(region, plant, capacity)):
            raise ConflictError(
                ErrorCode.CONFLICT,
                _(
                    "This plant changed after you opened this page. "
                    "Reload it to see the current details."
                ),
            )
        if plant.current_configuration_id is not None and any(
            name in form.data for name in CAPACITY_FIELDS
        ):
            raise DomainError(ErrorCode.INVALID_REQUEST)
        if not form.is_valid():
            return None
        site = form.site
        capacity_changed = False
        if isinstance(site, SiteInput):
            if capacity is None:
                raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
            revision, rows = capacity
            previous = rows[0]
            values = site.capacity_values()
            row = Row(
                previous.entry,
                cast(date, values.first_day),
                values.export_limit_mw,
                values.dc_capacity_mw,
            )
            if row != previous:
                save_capacity(
                    actor,
                    tenant_id,
                    region.pk,
                    plant.pk,
                    revision,
                    Correct(row),
                    platform=True,
                )
                capacity_changed = True
        parameters = site.parameters()
        location = site.location()
        parameters_changed = parameters != declared_parameters(plant)
        location_changed = (
            canonical_coordinate(location["latitude"]),
            canonical_coordinate(location["longitude"]),
            location["timezone"],
        ) != (region.latitude, region.longitude, region.timezone)
        if parameters_changed:
            revise_plant(
                actor,
                tenant_id,
                region.pk,
                plant.pk,
                parameters,
                expected_revision=plant.parameters_revision,
                platform=True,
            )
        if location_changed:
            correct_location(
                actor,
                region.pk,
                expected_revision=region.revision,
                reason=form.cleaned_data["reason"],
                **location,
            )
    return parameters_changed or capacity_changed, location_changed


@require_http_methods(["GET", "POST"])
def new_plant(request: HttpRequest, tenant_id: int, *, site: PlatformAdminSite) -> HttpResponse:
    tenant = get_object_or_404(Tenant, pk=tenant_id)
    form = SiteForm(
        form_data(request),
        initial={
            "timezone": DEFAULT_ZONE,
            "measurement_basis": MeasurementBasis.NET_EXPORT,
            "mounting_type": MountingType.UNKNOWN,
        },
    )

    zone = form["timezone"].value()
    if zone not in timezone_options():
        zone = DEFAULT_ZONE
    form.fields["capacities_from"].widget.attrs["max"] = local_day(timezone.now(), zone).isoformat()

    def create() -> HttpResponse:
        if not isinstance(form.site, SiteInput):
            raise DomainError(ErrorCode.INVALID_REQUEST)
        region = submit_site(
            cast(User, request.user),
            tenant.pk,
            form.site.parameters(),
            form.site.capacity_values(),
            platform=True,
            **form.site.location(),
        )
        messages.success(
            request,
            _("Plant %(name)s created.") % {"name": region.name},
        )
        return redirect("admin:workspace_plant", region_id=region.pk)

    return submitted(request, form, create) or form_page(
        site,
        request,
        "plant_new",
        _("Add plant"),
        {"tenant": tenant, "form": form, "timezones": timezone_options()},
    )


@require_http_methods(["GET", "POST"])
def plant_details_page(
    request: HttpRequest, region_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    region = get_object_or_404(Region.objects.active().select_related("tenant"), pk=region_id)
    plant = get_object_or_404(
        with_latest_capacity(Plant.objects.select_related("current_configuration", "submission")),
        region=region,
    )
    capacity = plant_capacity(plant)
    details = plant_details(region, plant, capacity)
    form = PlantDetailsForm(
        form_data(request),
        capacity_editable=plant.current_configuration_id is None,
        initial={
            **{name: _text(value) for name, value in details.items()},
            "expected_version": details_version(region, details),
        },
    )

    if request.method == "POST":
        try:
            saved = save_plant_details(cast(User, request.user), region.pk, form)
        except (Tenant.DoesNotExist, Region.DoesNotExist, Plant.DoesNotExist) as missing:
            raise Http404 from missing
        except ValidationError as error:
            if isinstance(error, DomainError) and error.field == "first_day":
                form.add_error("capacities_from", ValidationError(error.message, code=error.code))
            else:
                add_refusal(form, error)
        else:
            if saved is not None:
                parameters_changed, location_changed = saved
                if location_changed:
                    messages.success(request, _("Location saved. Plant in review."))
                elif parameters_changed:
                    messages.success(request, _("Plant saved."))
                else:
                    messages.info(request, _("Nothing changed."))
                return redirect("admin:workspace_plant", region_id=region.pk)

    rows = capacity[1] if capacity is not None and plant.current_configuration_id is None else ()
    today = local_day(timezone.now(), region.timezone)
    current = in_force(rows, today)
    return form_page(
        site,
        request,
        "plant_details",
        _("Edit plant"),
        {
            "region": region,
            "plant": plant,
            "form": form,
            "timezones": timezone_options(),
            "capacity_rows": [(row, row_state(row, current, today)) for row in reversed(rows[1:])],
            "location_request_pending": RegionLocationChangeRequest.objects.filter(
                region=region, status=LocationChangeStatus.PENDING
            ).exists(),
        },
        section="plants",
    )
