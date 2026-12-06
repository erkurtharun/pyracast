from datetime import datetime, timedelta

import pytest
from django.db.models import Model
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import UserLanguagePreference
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.forecasts.models import CollectionJob, RequestAttempt
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.models import (
    CalibrationActivation,
    CalibrationRun,
    Plant,
    PlantConfiguration,
    PlantEvent,
)
from pyracast.platform_admin.records import LIVE_ROWS
from pyracast.regions.models import AuditEvent, Region, RegionLocationChangeRequest
from tests.support.api import verified_admin
from tests.support.domain import NOW
from tests.support.notifications import SLOT, member_set, saved
from tests.support.plant_operations import make_plant
from tests.support.support_visits import (
    editing_on,
    operator_in_visit,
    support_headers,
    switch_editing,
)
from tests.support.workspace_screens import workspace_screens

pytestmark = pytest.mark.django_db(transaction=True)
DOTLESS_I = "\N{LATIN SMALL LETTER DOTLESS I}"


def records_of_one_plant(monkeypatch: pytest.MonkeyPatch) -> dict[type[Model], Model]:
    system, plant = make_plant(monkeypatch)
    configuration = PlantConfiguration.objects.get(plant=plant)
    run = CalibrationRun.objects.create(
        plant=plant,
        configuration=configuration,
        binding=system.binding,
        requested_by=system.member,
        window_start=NOW.date() - timedelta(days=7),
        window_end=NOW.date() - timedelta(days=1),
        cutoff_at=NOW,
    )
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=["default@example.com"],
        times=["10:00"],
        now=NOW,
    )
    snapshot = saved(system)
    (delivery,) = enqueue_due(SLOT)
    return {
        Region: system.region,
        RegionLocationChangeRequest: RegionLocationChangeRequest.objects.create(
            region=system.region,
            requested_by=system.member,
            base_revision=system.region.revision,
            latitude=41,
            longitude=29,
            timezone="Europe/Istanbul",
        ),
        AuditEvent: AuditEvent.objects.filter(region=system.region).earliest("pk"),
        SiteBinding: system.binding,
        CollectionJob: snapshot.job,
        RequestAttempt: RequestAttempt.objects.filter(binding=system.binding).earliest("pk"),
        NotificationDelivery: NotificationDelivery.objects.get(pk=delivery),
        Plant: plant,
        PlantConfiguration: configuration,
        CalibrationRun: run,
        CalibrationActivation: CalibrationActivation.objects.create(
            plant=plant, configuration=configuration, calibration=run
        ),
        PlantEvent: PlantEvent.objects.filter(plant=plant).earliest("pk"),
    }


def listed(client: Client, record: Model) -> bool:
    options = record._meta
    page = client.get(reverse(f"admin:{options.app_label}_{options.model_name}_changelist"))
    return bool(page.context["cl"].queryset.filter(pk=record.pk).exists())


def test_the_record_browser_leaves_out_every_record_of_a_trashed_plant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = records_of_one_plant(monkeypatch)
    region = records[Region]
    account_attempt = RequestAttempt.objects.create(
        provider_account=ProviderAccount.objects.get(),
        utc_day=NOW.date(),
        created_at=NOW,
        purpose="validation",
    )
    client, _ = verified_admin()
    assert records.keys() == LIVE_ROWS.keys()
    assert [
        model._meta.label for model, record in records.items() if not listed(client, record)
    ] == []

    Region.objects.filter(pk=region.pk).update(deleted_at=timezone.now())

    assert [model._meta.label for model, record in records.items() if listed(client, record)] == []
    assert listed(client, account_attempt)
    for view in ("change", "history"):
        page = client.get(reverse(f"admin:regions_region_{view}", args=(region.pk,)))
        assert (page.status_code, page["Location"]) == (302, "/admin/")


def test_the_record_browser_keeps_provider_account_events(monkeypatch: pytest.MonkeyPatch) -> None:
    system, _ = make_plant(monkeypatch)
    client, _ = verified_admin()
    Region.objects.filter(pk=system.region.pk).update(deleted_at=timezone.now())

    events = client.get("/admin/regions/auditevent/").context["cl"].result_list

    assert [event.provider_account_id for event in events] != []


def test_support_visits_show_their_workspace_and_accessed_data_read_only() -> None:
    from tests.support.domain import make_system

    tenant = make_system().tenant
    client, visit = operator_in_visit(tenant)
    assert (
        client.get(
            f"/api/tenants/{tenant.pk}/sites/", headers=support_headers(client, visit)
        ).status_code
        == 200
    )
    records = "/admin/accounts/supportvisit/"
    page = client.get(records, {"tenant_id": tenant.pk})
    assert page.status_code == 200
    assert b"Support visits" in page.content
    assert b"Ticket 12" in page.content
    assert b"Add support visit" not in page.content
    detail = client.get(f"{records}{visit.pk}/change/")
    assert detail.status_code == 200
    assert b"Data viewed" in detail.content
    assert "<p>sites · ".encode() in detail.content
    assert b'name="_save"' not in detail.content
    assert client.post(f"{records}{visit.pk}/change/", {}).status_code == 403
    assert client.get(f"{records}{visit.pk}/delete/").status_code == 404
    assert client.get(f"{records}add/").status_code == 404


def test_support_visit_filters_and_times_use_the_console_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts import support
    from pyracast.accounts.models import SupportClosing, SupportRead, Tenant
    from tests.support.domain import make_system
    from tests.support.support_visits import open_path, operator_in_visit, visits

    system = make_system()
    tenant = system.tenant
    other = Tenant.objects.create(name="Other workspace")
    client, closed = operator_in_visit(tenant)
    support.close(closed, SupportClosing.LEFT)
    assert client.post(open_path(other), {"reason": "Another visit"}).status_code == 303
    expired = visits().objects.get(tenant_id=other.pk)
    plant = Plant.objects.create(region=system.region, name="Removed plant")
    read = SupportRead.objects.create(
        visit=closed,
        resource="regions/plants/forecast",
        site_id=system.region.pk,
        read_at=closed.started_at,
    )
    plant.delete()
    closed.refresh_from_db()
    assert closed.closed_at is not None
    monkeypatch.setattr(timezone, "now", lambda: expired.ends_at)
    records = "/admin/accounts/supportvisit/"
    all_rows = client.get(records)
    assert set(all_rows.context["cl"].result_list) == {closed, expired}
    for value in ("", "abc", "9223372036854775808"):
        page = client.get(records, {"tenant_id": value})
        assert page.status_code == 200
        assert list(page.context["cl"].result_list) == []

    def formatted(moment: datetime) -> str:
        local = timezone.localtime(moment)
        return f"{local.day} {local:%b %Y, %H:%M %Z}"

    assert f"{formatted(closed.closed_at)} · Left".encode() in all_rows.content
    assert f"{formatted(expired.ends_at)} · Expired".encode() in all_rows.content
    detail = client.get(f"{records}{closed.pk}/change/")
    assert formatted(closed.started_at).encode() in detail.content
    assert (
        f"regions/plants/forecast · {system.region.pk} · {formatted(read.read_at)}".encode()
        in detail.content
    )
    assert b"Removed plant" not in detail.content
    assert str(closed.started_at).encode() not in detail.content


@pytest.mark.parametrize(
    ("language", "title"), [("en", "Data viewed"), ("tr", "Görüntülenen veriler")]
)
def test_the_console_lists_the_data_viewed_in_a_visit_oldest_first(
    language: str, title: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    screens = workspace_screens(monkeypatch)
    client, visit = operator_in_visit(screens.tenant)
    UserLanguagePreference.objects.update_or_create(
        user=visit.user, defaults={"language": language}
    )
    headers = support_headers(client, visit)
    paths = screens.paths()
    for name in ("sites", "forecast", "members"):
        assert client.get(paths[name], headers=headers).status_code == 200, name
    detail = client.get(f"/admin/accounts/supportvisit/{visit.pk}/change/")
    assert detail.status_code == 200
    html = detail.content.decode()
    assert f'<html lang="{language}"' in html
    assert title in html
    rows = (
        "<p>sites · ",
        f"<p>regions/plants/forecast · {screens.plant.name} · ",
        "<p>members · ",
    )
    positions = [html.index(row) for row in rows]
    assert positions == sorted(positions)


@pytest.mark.parametrize(
    ("language", "title", "on", "off", "none"),
    [
        ("en", "Changes", "Editing on", "Editing off", "No changes"),
        (
            "tr",
            "Değişiklikler",
            f"Düzenleme aç{DOTLESS_I}ld{DOTLESS_I}",
            f"Düzenleme kapand{DOTLESS_I}",
            "Değişiklik yok",
        ),
    ],
)
def test_the_console_lists_the_changes_of_a_visit_oldest_first(
    language: str, title: str, on: str, off: str, none: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    screens = workspace_screens(monkeypatch)
    client, visit = operator_in_visit(screens.tenant)
    UserLanguagePreference.objects.update_or_create(
        user=visit.user, defaults={"language": language}
    )
    assert (
        client.get(screens.paths()["sites"], headers=support_headers(client, visit)).status_code
        == 200
    )
    quiet = client.get(f"/admin/accounts/supportvisit/{visit.pk}/change/").content.decode()
    assert title in quiet
    assert f"<p>{none}</p>" in quiet

    editing_on(client, visit)
    switched = client.get(f"/admin/accounts/supportvisit/{visit.pk}/change/").content.decode()
    assert switched.index(f"<p>{on} · ") < switched.index(f"<p>{none}</p>")
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=1))
    outage = {
        "kind": "inverter",
        "title": "Console listed outage",
        "starts_at": (NOW - timedelta(days=1)).isoformat(),
        "ends_at": (NOW - timedelta(hours=23)).isoformat(),
        "available_dc_mw": 0,
    }
    written = client.post(
        screens.plant_path + "outages/",
        outage,
        content_type="application/json",
        headers=support_headers(client, visit),
    )
    assert written.status_code == 201
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=2))
    assert switch_editing(client, visit, False).status_code == 200

    html = client.get(f"/admin/accounts/supportvisit/{visit.pk}/change/").content.decode()
    assert "Data viewed" in html or "Görüntülenen veriler" in html
    rows = (
        f"<p>{on} · ",
        f"<p>POST regions/plants/outages · {screens.plant.name} · ",
        f"<p>{off} · ",
    )
    positions = [html.index(row) for row in rows]
    assert positions == sorted(positions)
    assert f"<p>{none}</p>" not in html
    assert "Console listed outage" not in html
