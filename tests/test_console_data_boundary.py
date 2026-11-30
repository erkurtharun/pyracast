"""The console data boundary is a release condition."""

import re
from html import escape
from urllib.parse import unquote_plus

import pytest
from django.contrib.contenttypes.models import ContentType
from django.db.models import Model
from django.urls import URLPattern, reverse

from pyracast.accounts.models import (
    OutboundMail,
    Tenant,
    WorkspaceAdminChange,
    WorkspaceMemberRemoval,
)
from pyracast.connections.models import SiteBinding
from pyracast.forecasts.models import CollectionJob, DispatcherStatus, RequestAttempt
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationSettings,
    ReminderSchedule,
)
from pyracast.plants import events
from pyracast.plants.models import (
    CalibrationActivation,
    CalibrationRun,
    Plant,
    PlantConfiguration,
    PlantEvent,
    PlantEventAction,
)
from pyracast.platform_admin.site import site
from pyracast.regions.models import AuditEvent, Region, RegionLocationChangeRequest
from pyracast.regions.operations import configure_binding, submit_region
from tests.support.api import verified_admin
from tests.support.console_records import (
    CALIBRATION_REASON,
    INVITATION_ADDRESS,
    MARKER_FORECAST,
    MARKER_MAIL,
    MARKER_METER,
    MARKER_OUTAGE_NOTE,
    MARKER_OUTAGE_TITLE,
    MARKER_RECIPIENT,
    MARKER_REQUEST_REASON,
    MARKER_UPLOAD,
    MEMBER_ADDRESS,
    ConsoleRecords,
)
from tests.support.console_records import console_records as console_records
from tests.support.domain import NOW
from tests.support.notifications import freeze

pytestmark = pytest.mark.django_db(transaction=True)

MARKERS = (
    str(MARKER_FORECAST),
    str(MARKER_FORECAST).replace(".", ","),
    str(MARKER_METER),
    str(MARKER_METER).replace(".", ","),
    MARKER_RECIPIENT,
    MARKER_MAIL,
    MARKER_UPLOAD,
    MARKER_OUTAGE_TITLE,
    MARKER_OUTAGE_NOTE,
    MARKER_REQUEST_REASON,
)

RECORD_MODELS: tuple[type[Model], ...] = (
    Tenant,
    WorkspaceAdminChange,
    WorkspaceMemberRemoval,
    SiteBinding,
    CollectionJob,
    DispatcherStatus,
    RequestAttempt,
    NotificationDelivery,
    NotificationSettings,
    OutboundMail,
    CalibrationActivation,
    CalibrationRun,
    Plant,
    PlantConfiguration,
    PlantEvent,
    AuditEvent,
    Region,
    RegionLocationChangeRequest,
)

PAGES = (
    ("index", (), 200),
    ("workspace_plants", (), 200),
    ("workspace_operations", (), 200),
    ("workspace_settings", (), 200),
    ("workspace_plant", ("region_id",), 200),
    ("workspace_plant_details", ("region_id",), 200),
    ("workspace_historical_import", ("region_id",), 200),
    ("workspace_tenants", (), 200),
    ("workspace_tenant_new", (), 200),
    ("workspace_tenant", ("tenant_id",), 200),
    ("workspace_tenant_name", ("tenant_id",), 200),
    ("workspace_tenant_administrator", ("tenant_id",), 200),
    ("workspace_invitation_new", ("tenant_id",), 200),
    ("workspace_member_removal", ("tenant_id", "user_id"), 200),
    ("workspace_plant_new", ("tenant_id",), 200),
    ("workspace_provider_accounts", (), 200),
    ("workspace_provider_account", ("account_id",), 200),
    ("jsi18n", (), 200),
    ("workspace_confirm", (), 200),
    ("login", (), 302),
    ("password_change", (), 302),
)
POST_ONLY = {
    "workspace_language",
    "logout",
    "workspace_decision",
    "workspace_invitation_reissue",
    "workspace_invitation_revocation",
    "workspace_provider_account_key",
    "workspace_provider_account_delay",
}
SEARCH_INPUT = re.compile(r'<input\b[^>]*\bid="searchbar"[^>]*>')
LINK = re.compile(r'\bhref="([^"<>]*)"')
SEARCH_ARGUMENT = re.compile(
    r"(?P<prefix>(?:\?|&amp;)(?:q=|_changelist_filters=q%3D))(?P<value>[^&#]*)"
)


def test_every_console_route_and_registration_has_a_data_boundary_check() -> None:
    patterns = [url for url in site.get_urls() if isinstance(url, URLPattern)]
    names = {url.name for url in patterns}
    assert len(patterns) == len(names)
    assert names == {name for name, _, _ in PAGES} | POST_ONLY | {None, "app_list", "view_on_site"}
    assert set(site._registry) == set(RECORD_MODELS)


def record_url(model: type[Model], view: str, *args: int | str) -> str:
    return reverse(f"admin:{model._meta.label_lower.replace('.', '_')}_{view}", args=args)


def console_pages(records: ConsoleRecords) -> list[tuple[str, int]]:
    arguments = {
        "region_id": records.system.region.pk,
        "tenant_id": records.system.tenant.pk,
        "user_id": records.system.member.pk,
        "account_id": records.system.account.pk,
    }
    pages = [
        (reverse(f"admin:{name}", args=[arguments[arg] for arg in args]), status)
        for name, args, status in PAGES
    ]
    for app in sorted({model._meta.app_label for model in RECORD_MODELS}):
        pages.append((reverse("admin:app_list", args=(app,)), 200))
    content_type = ContentType.objects.get_for_model(Plant)
    pages.append((reverse("admin:view_on_site", args=(content_type.pk, records.plant.pk)), 404))
    return pages


def record_pages() -> list[tuple[str, int]]:
    pages = []
    for model in RECORD_MODELS:
        pages.append((record_url(model, "changelist"), 200))
        ids = list(model._base_manager.order_by("pk").values_list("pk", flat=True))
        assert ids, model._meta.label
        for pk in ids:
            pages.extend((record_url(model, view, pk), 200) for view in ("change", "history"))
    return pages


def leaked_markers(html: str, query: str = "") -> list[str]:
    if query:
        value = f' value="{escape(query)}"'
        html = SEARCH_INPUT.sub(lambda match: match[0].replace(value, "", 1), html)
        html = LINK.sub(lambda match: f'href="{without_search_argument(match[1], query)}"', html)
    return [marker for marker in MARKERS if marker in html]


def without_search_argument(url: str, query: str) -> str:
    def strip_echo(match: re.Match[str]) -> str:
        prefix = match["prefix"]
        value = unquote_plus(match["value"])
        if "_changelist_filters=" in prefix:
            value = unquote_plus(value)
        return prefix if value == query else match[0]

    return SEARCH_ARGUMENT.sub(strip_echo, url)


@pytest.mark.parametrize("language", ["en", "tr"])
def test_the_console_keeps_customer_values_out_of_pages_and_records(
    console_records: ConsoleRecords,
    language: str,
) -> None:
    client, _ = verified_admin()
    client.defaults["HTTP_ACCEPT_LANGUAGE"] = language
    leaks = []
    for url, status in console_pages(console_records) + record_pages():
        response = client.get(url)
        assert response.status_code == status, url
        assert response.headers["Content-Language"] == language, url
        if markers := leaked_markers(response.content.decode()):
            leaks.append(f"{url} {markers}")

    for model in RECORD_MODELS:
        url = record_url(model, "changelist")
        for query in MARKERS:
            response = client.get(url, {"q": query})
            assert response.status_code == 200, (url, query)
            if markers := leaked_markers(response.content.decode(), query):
                leaks.append(f"{url} q={query} {markers}")

    system = console_records.system
    for name, args in (("workspace_plant", (system.region.pk,)), ("workspace_operations", ())):
        assert (
            console_records.plant.name.encode()
            in client.get(reverse(f"admin:{name}", args=args)).content
        )
    workspace = client.get(reverse("admin:workspace_tenant", args=(system.tenant.pk,)))
    assert MEMBER_ADDRESS.encode() in workspace.content
    assert not leaks, "\n".join(leaks)
    detail = client.get(record_url(NotificationDelivery, "change", console_records.delivery.pk))
    assert '<div class="readonly">1</div>' in detail.content.decode()


@pytest.mark.parametrize("path", ["forecasts/forecastresult", "plants/productionobservation"])
def test_meter_readings_and_forecast_results_have_no_console_records(
    console_records: ConsoleRecords,
    path: str,
) -> None:
    client, _ = verified_admin()
    row = console_records.result if path.startswith("forecasts/") else console_records.observation
    assert [
        client.get(f"/admin/{path}/{suffix}").status_code
        for suffix in ("", f"{row.pk}/change/", f"{row.pk}/history/")
    ] == [404, 404, 404]


def test_each_plant_event_declares_the_details_the_console_may_show() -> None:
    allowed = getattr(events, "CONSOLE_PLANT_EVENT_DETAILS", None)
    assert allowed is not None
    assert set(allowed) == set(PlantEventAction)
    for action, keys in allowed.items():
        assert keys <= events.PLANT_EVENT_DETAILS[action].keys(), action
    assert "file_name" not in allowed[PlantEventAction.PRODUCTION_CHANGED]


def test_the_console_shows_calibration_reasons_without_data_or_power_metrics(
    console_records: ConsoleRecords,
) -> None:
    client, _ = verified_admin()
    detail = client.get(record_url(CalibrationRun, "change", console_records.calibration.pk))
    assert detail.status_code == 200
    html = detail.content.decode()
    assert [marker for marker in (str(MARKER_METER), "power_regime_mw") if marker in html] == []
    assert f'<div class="readonly">{CALIBRATION_REASON}</div>' in html


def test_workspaces_keep_member_and_invitation_addresses(console_records: ConsoleRecords) -> None:
    client, _ = verified_admin()
    tenant = console_records.system.tenant
    detail = client.get(reverse("admin:workspace_tenant", args=(tenant.pk,)))
    assert detail.status_code == 200
    for address in (MEMBER_ADDRESS, INVITATION_ADDRESS):
        assert address.encode() in detail.content
    listed = client.get(reverse("admin:workspace_tenants"), {"q": MEMBER_ADDRESS})
    assert reverse("admin:workspace_tenant", args=(tenant.pk,)).encode() in listed.content


def test_the_plant_page_links_to_its_forecast_email_records(
    console_records: ConsoleRecords,
) -> None:
    system = console_records.system
    other = submit_region(
        system.member, system.tenant.pk, name="Other", latitude=41, longitude=30, timezone="UTC"
    )
    other_binding = configure_binding(
        system.admin,
        other.pk,
        provider_account_id=system.account.pk,
        site_id="other",
        capacity_kw=1,
        capacity_semantics_verified=True,
    )
    other_schedule = ReminderSchedule.objects.create(
        region=other, configured_by=system.member, effective_from=NOW
    )
    other_delivery = NotificationDelivery.objects.create(
        binding=other_binding,
        schedule=other_schedule,
        scheduled_for=NOW,
        preparation_deadline=NOW,
        available_at=NOW,
    )
    client, _ = verified_admin()
    region_id = system.region.pk
    page = client.get(reverse("admin:workspace_plant", args=(region_id,)))
    link = f"{record_url(NotificationDelivery, 'changelist')}?region={region_id}"
    assert f'href="{link}">Forecast email history</a>'.encode() in page.content
    listed = client.get(link)
    assert listed.status_code == 200
    assert list(listed.context["cl"].result_list) == [console_records.delivery]
    other_list = client.get(f"{record_url(NotificationDelivery, 'changelist')}?region={other.pk}")
    assert list(other_list.context["cl"].result_list) == [other_delivery]


@pytest.mark.parametrize(
    ("language", "label", "none", "plural", "singular", "empty"),
    [
        ("en", "Recipients", "None", "3 recipients", "1 recipient", "No recipients"),
        (
            "tr",
            "Al\u0131c\u0131lar",
            "Yok",
            "3 al\u0131c\u0131",
            "1 al\u0131c\u0131",
            "Al\u0131c\u0131 yok",
        ),
    ],
)
def test_console_counts_the_frozen_envelope_and_only_active_candidates_before_transmit(
    console_records: ConsoleRecords,
    language: str,
    label: str,
    none: str,
    plural: str,
    singular: str,
    empty: str,
) -> None:
    delivery = console_records.delivery
    freeze(delivery, [MARKER_RECIPIENT, "second@example.com", "third@example.com"])
    delivery.recipient_rows.exclude(address=MARKER_RECIPIENT).update(revoked=True)
    client, _ = verified_admin()
    client.defaults["HTTP_ACCEPT_LANGUAGE"] = language
    operations = reverse("admin:workspace_operations")
    plant = reverse("admin:workspace_plant", args=(console_records.system.region.pk,))
    for count, plant_text, transmit in ((1, singular, None), (3, plural, NOW)):
        delivery.transmit_started_at = transmit
        delivery.save(update_fields=("transmit_started_at",))
        assert f'<td data-label="{label}">{count}</td>'.encode() in client.get(operations).content
        assert f'<p class="row-meta">{plant_text}</p>'.encode() in client.get(plant).content

    delivery.transmit_started_at = None
    delivery.status = "skipped"
    delivery.last_error = "no_recipients"
    delivery.save(update_fields=("transmit_started_at", "status", "last_error"))
    delivery.recipient_rows.update(revoked=True)
    assert (
        f'<td data-label="{label}"><span class="muted">{none}</span></td>'.encode()
        in client.get(operations).content
    )
    assert f'<p class="row-meta">{empty}</p>'.encode() in client.get(plant).content


@pytest.mark.parametrize(
    ("kind", "complete", "note"),
    [
        ("saved_partial", False, "Partial forecast"),
        ("unavailable", None, "Forecast unavailable"),
    ],
)
def test_delivery_outcomes_keep_their_operational_context(
    console_records: ConsoleRecords,
    kind: str,
    complete: bool | None,
    note: str,
) -> None:
    delivery = console_records.delivery
    NotificationDelivery.objects.filter(pk=delivery.pk).update(
        forecast_kind=kind,
        forecast_complete=complete,
        prepared_at=NOW,
        status="sent",
        sent_at=NOW,
        transmit_started_at=NOW,
        attempts=3,
    )
    client, _ = verified_admin()
    operations = client.get(reverse("admin:workspace_operations"))
    for text in (
        f'<span class="row-meta">{note}</span>',
        ">Sent</span>",
        '<td data-label="Attempts">3</td>',
        'data-label="Scheduled for"><time',
        'data-label="Accepted"><time',
        'data-label="Last error">',
    ):
        assert text.encode() in operations.content

    plant = client.get(reverse("admin:workspace_plant", args=(console_records.system.region.pk,)))
    assert b">Sent</span> <time" in plant.content
    detail = client.get(record_url(NotificationDelivery, "change", delivery.pk))
    assert b'<div class="readonly">Sent</div>' in detail.content
    for field in ("attempts", "last_error", "scheduled_for", "sent_at"):
        assert f"field-{field}".encode() in detail.content


def test_calibration_records_keep_status_factor_and_window_where_rendered(
    console_records: ConsoleRecords,
) -> None:
    client, _ = verified_admin()
    run = console_records.calibration
    listed = client.get(record_url(CalibrationRun, "changelist"))
    assert record_url(CalibrationRun, "change", run.pk).encode() in listed.content
    assert b"ready" in listed.content.lower()
    detail = client.get(record_url(CalibrationRun, "change", run.pk))
    for field in ("status", "factor", "window_start", "window_end"):
        assert f"field-{field}".encode() in detail.content
    assert b'<div class="readonly">0.5</div>' in detail.content
    operations = client.get(reverse("admin:workspace_operations"))
    (row,) = operations.context["calibrations"]
    assert (row["status"], row["window_start"], row["window_end"]) == (
        run.status,
        run.window_start,
        run.window_end,
    )
    assert b'<td data-label="Period">' in operations.content
