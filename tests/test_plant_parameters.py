import json
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from math import copysign
from threading import Barrier
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DataError, IntegrityError, close_old_connections, connection, transaction
from django.test import Client

from pyracast.accounts.authorization import Member
from pyracast.errors import DomainError, ErrorCode
from pyracast.forecasts.validation import validate_binding
from pyracast.plants.approval import (
    approve_region,
    decide_review,
    fingerprint_of,
    resubmit_region,
)
from pyracast.plants.management.commands.configure_plant import Command as ConfigurePlant
from pyracast.plants.models import Plant, PlantConfiguration, PlantEvent, PlantSubmission
from pyracast.plants.operations import create_plant, revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.serializers import PlantInput
from pyracast.plants.sites import submit_site
from pyracast.platform_admin.read_models import recent_activity_context
from pyracast.regions.models import AuditEvent, Region
from pyracast.regions.operations import configure_binding, request_location_change
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW, FakeAdapter, System, make_system

pytestmark = pytest.mark.django_db(transaction=True)

VALUES: dict[str, Any] = {"name": "Plant", "dc_capacity_mw": 130, "export_limit_mw": 100}
SITE: dict[str, Any] = {
    **VALUES,
    "name": "New plant",
    "latitude": 41.5,
    "longitude": 30.5,
    "timezone": "Europe/Istanbul",
}
INF, NAN = float("inf"), float("nan")


def declared_plant(*, approved: bool) -> tuple[System, Plant]:
    system = make_system(approved=approved)
    plant = create_plant(
        Member(system.member), system.tenant.pk, system.region.pk, PlantParameters(**VALUES)
    )
    assert (plant.current_configuration_id is not None) is approved
    return system, plant


def session(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def plant_url(system: System, plant: Plant) -> str:
    return f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"


def listed(client: Client, system: System) -> dict[str, Any]:
    response = client.get(f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/")
    assert response.status_code == 200, response.content
    row: dict[str, Any] = response.json()["results"][0]
    return row


def save(client: Client, system: System, plant: Plant, **body: Any) -> Any:
    return client.put(plant_url(system, plant), {**VALUES, **body}, content_type="application/json")


def declarations(plant: Plant) -> int:
    return (
        PlantConfiguration.objects.filter(plant=plant).count()
        + PlantEvent.objects.filter(plant=plant, action="submission_saved").count()
    )


@pytest.mark.parametrize("approved", [False, True], ids=["pending", "approved"])
def test_a_save_from_an_older_revision_is_refused_with_the_current_plant(approved: bool) -> None:
    system, plant = declared_plant(approved=approved)
    first, second = session(system.member), session(system.member)
    seen = listed(first, system)["parameters_revision"]
    assert listed(second, system)["parameters_revision"] == seen

    saved = save(first, system, plant, dc_capacity_mw=140, expected_revision=seen)
    assert saved.status_code == 200, saved.content
    assert saved.json()["parameters_revision"] == seen + 1
    written = declarations(plant)

    refused = save(second, system, plant, export_limit_mw=90, expected_revision=seen)
    assert refused.status_code == 409, refused.content
    body = refused.json()
    assert body["code"] == "plant_parameters_changed"
    assert body["current"]["parameters_revision"] == seen + 1
    assert body["current"]["parameters"]["dc_capacity_mw"] == 140
    assert body["current"]["parameters"]["export_limit_mw"] == 100
    assert declarations(plant) == written

    retried = save(
        second, system, plant, dc_capacity_mw=140, export_limit_mw=90, expected_revision=seen + 1
    )
    assert retried.status_code == 200, retried.content
    assert retried.json()["parameters_revision"] == seen + 2
    assert retried.json()["parameters"]["export_limit_mw"] == 90


def test_two_sessions_saving_from_one_revision_at_once_let_exactly_one_win() -> None:
    system, plant = declared_plant(approved=True)
    seen = listed(session(system.member), system)["parameters_revision"]
    barrier = Barrier(2)

    def submit(capacity: float) -> int:
        close_old_connections()
        try:
            client = session(User.objects.get(pk=system.member.pk))
            barrier.wait(timeout=10)
            response = save(client, system, plant, dc_capacity_mw=capacity, expected_revision=seen)
            return int(response.status_code)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = sorted(pool.map(submit, (140, 150)))
    assert codes == [200, 409]
    assert PlantConfiguration.objects.filter(plant=plant).count() == 2
    plant.refresh_from_db()
    assert plant.parameters_revision == seen + 1


def test_an_unchanged_save_from_an_older_revision_keeps_the_current_revision() -> None:
    system, plant = declared_plant(approved=True)
    client = session(system.member)
    seen = listed(client, system)["parameters_revision"]
    assert (
        save(client, system, plant, dc_capacity_mw=140, expected_revision=seen).status_code == 200
    )
    written = declarations(plant)

    replayed = save(client, system, plant, dc_capacity_mw=140, expected_revision=seen)

    assert replayed.status_code == 200, replayed.content
    assert replayed.json()["parameters_revision"] == seen + 1
    assert declarations(plant) == written


CHANGES: dict[str, dict[str, Any]] = {
    "name": {"name": "Renamed"},
    "dc_capacity_mw": {"dc_capacity_mw": 131},
    "inverter_capacity_mw": {"inverter_capacity_mw": 120},
    "export_limit_mw": {"export_limit_mw": None},
    "measurement_basis": {"measurement_basis": "ac_generation"},
    "mounting_type": {"mounting_type": "tracking"},
    "surface_tilt_degrees": {"mounting_type": "fixed", "surface_tilt_degrees": 20},
    "surface_azimuth_degrees": {"mounting_type": "fixed", "surface_azimuth_degrees": 180},
}


@pytest.mark.parametrize("approved", [False, True], ids=["pending", "approved"])
@pytest.mark.parametrize("field", CHANGES)
def test_a_change_of_any_declared_value_advances_the_revision(approved: bool, field: str) -> None:
    system, plant = declared_plant(approved=approved)
    client = session(system.member)
    seen = listed(client, system)["parameters_revision"]

    response = save(client, system, plant, **CHANGES[field], expected_revision=seen)

    assert response.status_code == 200, response.content
    assert response.json()["parameters_revision"] == seen + 1
    assert save(client, system, plant, expected_revision=seen).status_code == 409


def test_a_plant_rejected_after_returning_to_review_keeps_an_edit_for_its_next_approval() -> None:
    system, plant = declared_plant(approved=True)
    replacement = configure_binding(
        system.admin,
        system.region.pk,
        provider_account_id=system.account.pk,
        site_id="replacement",
        capacity_kw=1,
        capacity_semantics_verified=True,
    )
    decide_review(system.admin, system.region.pk, "reject", reason="Check the export limit.")

    revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(**{**VALUES, "export_limit_mw": 90}),
    )

    client = session(system.member)
    edited = listed(client, system)
    assert edited["parameters"]["export_limit_mw"] == 90
    assert edited["current_configuration"]["export_limit_mw"] == 100
    region = Region.objects.get(pk=system.region.pk)
    resubmit_region(
        Member(system.member), system.tenant.pk, region.pk, expected_revision=region.revision
    )
    validate_binding(system.admin, replacement.pk, FakeAdapter(), NOW)
    approve_region(system.admin, region.pk, replacement.pk, NOW)
    plant.refresh_from_db()
    configuration = plant.current_configuration
    assert configuration is not None
    assert (configuration.binding_id, configuration.export_limit_mw) == (replacement.pk, 90)
    assert listed(client, system)["parameters"]["export_limit_mw"] == 90


FIELD_ERRORS: list[tuple[dict[str, Any], str]] = [
    ({"name": " "}, "name"),
    ({"name": "x" * 201}, "name"),
    ({"name": "Plant\x00A"}, "name"),
    ({"dc_capacity_mw": 0}, "dc_capacity_mw"),
    ({"dc_capacity_mw": True}, "dc_capacity_mw"),
    ({"dc_capacity_mw": NAN}, "dc_capacity_mw"),
    ({"inverter_capacity_mw": INF}, "inverter_capacity_mw"),
    ({"export_limit_mw": -1}, "export_limit_mw"),
    ({"measurement_basis": "dc"}, "measurement_basis"),
    ({"mounting_type": "dual_axis"}, "mounting_type"),
    ({"mounting_type": "unknown", "surface_tilt_degrees": 0}, "mounting_type"),
    ({"mounting_type": "fixed", "surface_tilt_degrees": 91}, "surface_tilt_degrees"),
    ({"mounting_type": "fixed", "surface_azimuth_degrees": 360}, "surface_azimuth_degrees"),
]


@pytest.mark.parametrize(("arguments", "field"), FIELD_ERRORS)
def test_a_refused_plant_value_names_its_field(arguments: dict[str, Any], field: str) -> None:
    system = make_system()
    with pytest.raises(DomainError) as error:
        create_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            PlantParameters(**{**VALUES, **arguments}),
        )
    assert (error.value.code, error.value.field) == ("invalid_request", field)
    assert not Plant.objects.exists()


def test_the_plant_command_reports_why_a_value_was_refused() -> None:
    system = make_system(approved=True)
    with pytest.raises(CommandError, match="Enter a number greater than zero"):
        call_command(
            "configure_plant",
            username="member",
            region_id=system.region.pk,
            name="Plant",
            dc_capacity_mw=0.0,
        )


def test_the_plant_command_help_says_a_revision_replaces_every_value_without_a_check() -> None:
    parser = ConfigurePlant().create_parser("manage.py", "configure_plant")
    text = " ".join(parser.format_help().split())
    assert "replaces every value" in text
    assert "Without --expected-revision it overwrites" in text


def revise_by_command(system: System, plant: Plant, **options: Any) -> str:
    out = StringIO()
    call_command(
        "configure_plant",
        username="member",
        region_id=system.region.pk,
        plant_id=plant.pk,
        name="Plant",
        dc_capacity_mw=140.0,
        export_limit_mw=100.0,
        stdout=out,
        **options,
    )
    return out.getvalue().strip()


def test_the_plant_command_refuses_a_revision_other_than_the_expected_one() -> None:
    system, plant = declared_plant(approved=True)
    revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(**{**VALUES, "export_limit_mw": 90}),
    )
    written = declarations(plant)

    with pytest.raises(CommandError, match="The technical details changed after you opened them"):
        revise_by_command(system, plant, expected_revision=1)

    plant.refresh_from_db()
    assert plant.parameters_revision == 2
    assert declarations(plant) == written
    assert plant.current_configuration is not None
    assert plant.current_configuration.export_limit_mw == 90


@pytest.mark.parametrize("expected", [{"expected_revision": 1}, {}], ids=["checked", "unchecked"])
def test_the_plant_command_prints_the_revision_before_and_after(expected: dict[str, int]) -> None:
    system, plant = declared_plant(approved=True)

    printed = revise_by_command(system, plant, **expected)

    plant.refresh_from_db()
    assert plant.parameters_revision == 2
    assert printed == (
        f"Plant {plant.pk}, configuration {plant.current_configuration_id}, "
        "parameters revision 1 to 2."
    )


def test_the_plant_command_says_when_a_revision_changed_nothing() -> None:
    system, plant = declared_plant(approved=True)
    revise_by_command(system, plant)

    printed = revise_by_command(system, plant, expected_revision=2)

    plant.refresh_from_db()
    assert plant.parameters_revision == 2
    assert printed == (
        f"Plant {plant.pk}, configuration {plant.current_configuration_id}, "
        "parameters revision 2 unchanged."
    )


@pytest.mark.parametrize(
    ("export_limit_mw", "printed"),
    [(100, "parameters revision 2 unchanged."), (90, "parameters revision 2 to 3.")],
    ids=["same_values_saved_meanwhile", "other_values_saved_meanwhile"],
)
def test_the_plant_command_prints_the_revision_it_started_from_under_the_plant_lock(
    export_limit_mw: float, printed: str
) -> None:
    system, plant = declared_plant(approved=True)

    def save_meanwhile() -> None:
        revise_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            PlantParameters(name="Plant", dc_capacity_mw=140, export_limit_mw=export_limit_mw),
        )

    _, output = behind_open_transaction(save_meanwhile, lambda: revise_by_command(system, plant))

    plant.refresh_from_db()
    assert output == (
        f"Plant {plant.pk}, configuration {plant.current_configuration_id}, {printed}"
    )


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"expected_revision": 1}, "--expected-revision requires --plant-id"),
        ({"expected_revision": 0, "with_plant": True}, "--expected-revision must be at least 1"),
        ({"expected_revision": -1, "with_plant": True}, "--expected-revision must be at least 1"),
    ],
    ids=["without_a_plant", "zero", "negative"],
)
def test_the_plant_command_refuses_an_unusable_expected_revision_before_writing(
    options: dict[str, Any], message: str
) -> None:
    system = make_system(approved=True)
    plant_id = None
    if options.pop("with_plant", False):
        plant_id = create_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            PlantParameters(name="Plant", dc_capacity_mw=140, export_limit_mw=100),
        ).pk
    events = PlantEvent.objects.count()

    with pytest.raises(CommandError, match=message):
        call_command(
            "configure_plant",
            username="member",
            region_id=system.region.pk,
            plant_id=plant_id,
            name="Plant",
            dc_capacity_mw=140.0,
            export_limit_mw=100.0,
            **options,
        )

    assert Plant.objects.count() == (0 if plant_id is None else 1)
    assert PlantEvent.objects.count() == events
    assert all(plant.parameters_revision == 1 for plant in Plant.objects.all())


@pytest.mark.parametrize("field", ["surface_tilt_degrees", "surface_azimuth_degrees"])
def test_a_negative_zero_angle_is_the_same_value_as_zero(field: str) -> None:
    fixed: dict[str, Any] = {"name": "P", "dc_capacity_mw": 1, "mounting_type": "fixed"}
    negative: dict[str, Any] = {**fixed, field: -0.0}
    positive: dict[str, Any] = {**fixed, field: 0.0}
    signed = PlantParameters(**negative)

    assert copysign(1, getattr(signed, field)) == 1
    assert signed == PlantParameters(**positive)


FIXED: dict[str, Any] = {"name": "P", "dc_capacity_mw": 1, "mounting_type": "fixed"}
NUMERIC_FIELDS = (
    "dc_capacity_mw",
    "inverter_capacity_mw",
    "export_limit_mw",
    "surface_tilt_degrees",
    "surface_azimuth_degrees",
)


def _declared_hash(**values: Any) -> str:
    return fingerprint_of([(Plant(pk=1, name="P"), PlantSubmission(**values))])


@pytest.mark.parametrize(
    ("field", "integer", "number"),
    [
        ("dc_capacity_mw", 100, 100.0),
        ("inverter_capacity_mw", 4, 4.0),
        ("export_limit_mw", 3, 3.0),
        ("surface_tilt_degrees", 0, 0.0),
        ("surface_tilt_degrees", 0, -0.0),
        ("surface_azimuth_degrees", 180, 180.0),
    ],
    ids=repr,
)
def test_an_integer_and_the_equal_float_are_one_plant_value_and_one_hash(
    field: str, integer: int, number: float
) -> None:
    typed = PlantParameters(**{**FIXED, field: integer})
    value = getattr(typed, field)

    assert type(value) is float
    assert copysign(1, value) == 1
    assert json.dumps(typed.declared()) == json.dumps(
        PlantParameters(**{**FIXED, field: number}).declared()
    )
    assert _declared_hash(**{field: integer}) == _declared_hash(**{field: number})


@pytest.mark.parametrize("field", NUMERIC_FIELDS)
def test_a_boolean_stays_refused_as_a_plant_number_and_hashes_apart_from_one(field: str) -> None:
    with pytest.raises(DomainError) as refused:
        PlantParameters(**{**FIXED, field: True})

    assert refused.value.field == field
    assert _declared_hash(**{field: True}) != _declared_hash(**{field: 1.0})


DECLARED = {
    "dc_capacity_mw": 1,
    "inverter_capacity_mw": None,
    "export_limit_mw": None,
    "measurement_basis": "net_export",
    "mounting_type": "fixed",
    "surface_tilt_degrees": None,
    "surface_azimuth_degrees": None,
}
PROBES: list[dict[str, Any]] = [
    *({"dc_capacity_mw": value} for value in (-1, 0, 0.0, 1e-9, 100, 100.0, 1e300, INF, NAN)),
    *({"inverter_capacity_mw": value} for value in (None, 0, 1e-9, 4, 4.0, INF)),
    *({"export_limit_mw": value} for value in (None, -1, 1e-9, 3, 3.0, NAN)),
    *({"measurement_basis": value} for value in ("net_export", "ac_generation", "dc")),
    *({"mounting_type": value} for value in ("unknown", "fixed", "tracking", "dual_axis")),
    *({"surface_tilt_degrees": value} for value in (-1e-9, -0.0, 0, 0.0, 90, 90.0, 90.000001, NAN)),
    *(
        {"surface_azimuth_degrees": value}
        for value in (-1e-9, -0.0, 0, 0.0, 180, 180.0, 359.999999, 360, INF)
    ),
    {"mounting_type": "tracking", "surface_tilt_degrees": 10},
    {"mounting_type": "unknown", "surface_azimuth_degrees": 10},
]


class _UndoneError(Exception):
    pass


def _stored(create: Any) -> bool:
    try:
        with transaction.atomic():
            create()
            raise _UndoneError
    except _UndoneError:
        return True
    except IntegrityError:
        return False


def _accepted_by_the_operation(system: System, plant: Plant, values: dict[str, Any]) -> bool:
    try:
        with transaction.atomic():
            revise_plant(
                Member(system.member),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                PlantParameters(name="P", **values),
            )
            raise _UndoneError
    except _UndoneError:
        return True
    except ValidationError:
        return False


@pytest.mark.parametrize("probe", PROBES, ids=repr)
def test_stored_checks_the_input_and_the_operation_accept_the_same_plant_values(
    probe: dict[str, Any],
) -> None:
    system, plant = declared_plant(approved=True)
    values = {**DECLARED, **probe}
    accepted = {
        "submission": _stored(
            lambda: PlantSubmission.objects.create(
                plant=plant, submitted_by=system.member, **values
            )
        ),
        "configuration": _stored(
            lambda: PlantConfiguration.objects.create(
                plant=plant,
                region=system.region,
                binding=system.binding,
                region_revision=system.binding.region_revision,
                latitude=system.binding.latitude,
                longitude=system.binding.longitude,
                timezone=system.binding.timezone,
                revision=99,
                created_by=system.member,
                **values,
            )
        ),
        "input": PlantInput(data={"name": "P", **values}).is_valid(),
        "operation": _accepted_by_the_operation(system, plant, values),
    }
    assert len(set(accepted.values())) == 1, accepted


def _refused_field(name: str) -> str | None:
    try:
        PlantParameters(name=name, dc_capacity_mw=1)
    except DomainError as error:
        return error.field
    return None


def _stored_name(region: Region, name: str) -> bool:
    try:
        return _stored(lambda: Plant.objects.create(region=region, name=name))
    except DataError, ValueError:
        return False


@pytest.mark.parametrize("name", ["P", "  P  ", "x" * 200, "x" * 201, "Plant\x00A"], ids=repr)
def test_the_typed_value_the_input_and_the_database_accept_the_same_plant_names(name: str) -> None:
    system = make_system()
    refused = _refused_field(name)
    assert refused in (None, "name")
    accepted = {
        "typed": refused is None,
        "input": PlantInput(data={"name": name, **DECLARED}).is_valid(),
        "database": _stored_name(system.region, name),
    }
    assert len(set(accepted.values())) == 1, accepted


@pytest.mark.parametrize(
    "zone", ["Europe\\Istanbul", "posix/Europe/Istanbul", "right/UTC", "Mars/Base"]
)
def test_a_zone_outside_the_available_zones_is_refused_naming_the_field(zone: str) -> None:
    system = make_system(approved=True)
    response = session(system.member).post(
        f"/api/tenants/{system.tenant.pk}/sites/",
        {**SITE, "timezone": zone},
        content_type="application/json",
        headers={"Accept-Language": "tr"},
    )
    assert response.status_code == 400, response.content
    assert response.json()["code"] == "invalid_request"
    assert response.json()["fields"] == {"timezone": "Bir saat dilimi seçin."}
    with pytest.raises(DomainError) as error:
        request_location_change(
            Member(system.member),
            system.region.pk,
            system.tenant.pk,
            expected_revision=system.region.revision,
            latitude=41,
            longitude=30,
            timezone=zone,
        )
    assert error.value.field == "timezone"
    assert Region.objects.count() == 1


def test_a_site_submission_records_one_creation_event_the_console_lists() -> None:
    system = make_system()
    response = session(system.member).post(
        f"/api/tenants/{system.tenant.pk}/sites/", SITE, content_type="application/json"
    )
    assert response.status_code == 201, response.content
    region_id = response.json()["id"]
    events = AuditEvent.objects.filter(region_id=region_id)
    assert [(event.action, event.actor_id, event.revision) for event in events] == [
        ("region_created", system.member.pk, 1)
    ]
    assert recent_activity_context(region_id)[0]["action_label"] == "Plant sent for approval"


def test_a_site_submission_failing_after_its_location_records_no_creation_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system()
    events = AuditEvent.objects.count()

    def refuse(*_arguments: object, **_keywords: object) -> None:
        raise DomainError(ErrorCode.LOCATION_ALREADY_HAS_PLANT)

    monkeypatch.setattr("pyracast.plants.sites.create_plant", refuse)
    with pytest.raises(DomainError):
        submit_site(
            Member(system.member),
            system.tenant.pk,
            PlantParameters(**VALUES),
            latitude=41.5,
            longitude=30.5,
            timezone="Europe/Istanbul",
        )
    assert AuditEvent.objects.count() == events
    assert Region.objects.count() == 1
