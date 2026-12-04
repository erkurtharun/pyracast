import re
from datetime import date, timedelta

import pytest
from django.test import Client
from django.urls import reverse

from pyracast.accounts.models import OutboundMail
from pyracast.connections.models import SiteBinding
from pyracast.forecasts.models import CollectionJob
from pyracast.forecasts.validation import validate_binding
from pyracast.plants.approval import approve_region, decide_review
from pyracast.plants.models import Plant, PlantConfiguration, PlantMethodFacts
from pyracast.regions.models import AuditEvent, Region
from pyracast.regions.operations import configure_binding, correct_location
from tests.support.admin_setup import admin_system, form_fields, submitted_plant
from tests.support.api import verified_admin
from tests.support.domain import NOW, FakeAdapter, System
from tests.support.method_email import issue
from tests.support.method_issues import FACTS, HISTORY_FROM
from tests.support.ob4 import (
    APPROVED_AT,
    MORNING,
    SiteFree,
    approve_without_site,
    site_free_approval,
)
from tests.support.ob4 import site_free as site_free

pytestmark = pytest.mark.django_db(transaction=True)

SETUP_CHANGED = "The plant changed after this page opened. Reload the plant and review it again."
STATUS_CHANGED = (
    "The review status changed after this page opened. Reload the plant and review it again."
)


def plant_url(region: Region) -> str:
    return reverse("admin:workspace_plant", args=(region.pk,))


def get_html(client: Client, url: str, language: str = "en") -> str:
    response = client.get(url, headers={"Accept-Language": language})
    assert response.status_code == 200
    return response.content.decode()


def steps(html: str) -> list[str]:
    return re.findall(r'<span class="step-name">([^<]+)</span>', html)


def assert_approve_ends_plant_panel(html: str, label: str) -> None:
    details = re.search(
        r'<section [^>]*aria-labelledby="details-title"[^>]*>(.*?)</section>', html, re.S
    )
    assert details is not None
    panel = details[1]
    assert re.search(rf'<button [^>]*value="approve"[^>]*>{label}</button>', panel)
    assert " disabled" not in panel[panel.index('value="approve"') :]
    assert re.search(rf">{label}</button>\s*(?:</div>\s*)?</form>\s*$", panel)
    assert 'id="approval-title"' not in html


@pytest.mark.parametrize(
    ("language", "connection", "submission", "approved", "approve", "history", "collection"),
    [
        (
            "en",
            "Connection",
            "Plant sent for approval",
            "Plant approved",
            "Approve plant",
            "Forecast email history",
            "Data collection",
        ),
        (
            "tr",
            "Bağlant\u0131",
            "Santral onaya gönderildi",
            "Santral onayland\u0131",
            "Santrali onayla",
            "Tahmin e-postas\u0131 geçmişi",
            "Veri toplama",
        ),
    ],
)
def test_pending_plant_without_a_site_shows_only_plant_review_actions(
    site_free: SiteFree,
    language: str,
    connection: str,
    submission: str,
    approved: str,
    approve: str,
    history: str,
    collection: str,
) -> None:
    html = get_html(site_free.client, plant_url(site_free.region), language)

    assert f"<dt>{connection}</dt>" not in html
    for panel in ("historical-title", "provider-title"):
        assert f'id="{panel}"' not in html
    assert 'value="validate"' not in html
    assert f"<h3>{collection}</h3>" not in html
    assert f"<h3>{history}</h3>" in html
    assert steps(html) == [submission, approved]
    assert_approve_ends_plant_panel(html, approve)
    assert form_fields(html.encode(), "approve")["binding_id"] == ""


@pytest.mark.parametrize(
    ("language", "connection", "latest", "empty"),
    [
        ("en", "Connection", "Latest forecast", "No forecast yet."),
        ("tr", "Bağlant\u0131", "Son tahmin", "Henüz tahmin yok."),
    ],
)
def test_lists_show_latest_forecast_and_hide_connection_for_a_plant_without_a_site(
    site_free: SiteFree, language: str, connection: str, latest: str, empty: str
) -> None:
    client = site_free.client
    urls = (
        reverse("admin:workspace_plants"),
        reverse("admin:workspace_tenant", args=(site_free.tenant.pk,)),
        reverse("admin:index"),
    )
    listing, workspace, overview = (get_html(client, url, language) for url in urls)

    for html in (listing, workspace, overview):
        assert f'href="{plant_url(site_free.region)}"' in html
        assert "badge--not-configured" not in html
    assert f'data-label="{connection}"' not in listing
    assert f'data-label="{latest}"' in listing
    assert empty in listing


@pytest.mark.parametrize(
    ("language", "latest", "empty", "missing"),
    [
        ("en", "Latest forecast", "No forecast yet.", "Forecast details missing."),
        ("tr", "Son tahmin", "Henüz tahmin yok.", "Tahmin bilgileri eksik."),
    ],
)
def test_approved_plant_without_a_site_shows_its_first_issue(
    site_free: SiteFree, language: str, latest: str, empty: str, missing: str
) -> None:
    assert approve_without_site(site_free).status_code == 302
    url = plant_url(site_free.region)
    html = get_html(site_free.client, url, language)
    assert 'value="approve"' not in html
    assert html.index(f"<dt>{latest}</dt>") < html.index(empty) < html.index(missing)

    site_free.plant.refresh_from_db()
    facts = PlantMethodFacts.objects.create(
        plant=site_free.plant,
        revision=1,
        altitude_m=1000,
        history_from=HISTORY_FROM,
        facts=FACTS,
        recorded_at=APPROVED_AT + timedelta(hours=2),
        actor=site_free.operator,
        reason="Use the dated capacity declaration",
    )
    saved = issue(facts, MORNING.date() + timedelta(days=1), MORNING, 50)
    timestamp = f'datetime="{saved.issued_at.isoformat()}"'
    html = get_html(site_free.client, url, language)
    assert empty not in html
    assert missing not in html
    assert re.search(rf"<dt>{latest}</dt>\s*<dd>.*?{re.escape(timestamp)}.*?</dd>", html, re.S)
    listing = get_html(site_free.client, reverse("admin:workspace_plants"), language)
    assert re.search(rf'<td data-label="{latest}">.*?{re.escape(timestamp)}.*?</td>', listing, re.S)


@pytest.fixture
def provider_plant() -> System:
    system = admin_system()
    submitted_plant(system)
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW - timedelta(hours=1))
    return system


def test_approved_provider_plant_keeps_validation_and_uses_the_short_approval_message(
    provider_plant: System,
) -> None:
    system = provider_plant
    client, _ = verified_admin()
    url = plant_url(system.region)
    page = client.get(url)
    response = client.post(
        url, {**form_fields(page.content, "approve"), "action": "approve"}, follow=True
    )
    assert response.status_code == 200
    html = response.content.decode()

    assert 'value="validate"' in html
    assert 'value="approve"' not in html
    assert steps(html) == [
        "Plant sent for approval",
        "Private connection saved",
        "Connection validated",
        "Plant approved",
    ]
    assert re.search(r'role="status">Plant approved\.</p>', html)
    assert "<dt>Latest forecast</dt>" in html


def test_moved_provider_plant_keeps_history_without_an_unusable_validation_action(
    provider_plant: System,
) -> None:
    system = provider_plant
    approve_region(system.admin, system.region.pk, system.binding.pk, NOW)
    correct_location(
        system.admin,
        system.region.pk,
        expected_revision=1,
        latitude=39,
        longitude=35,
        timezone="Europe/Istanbul",
    )
    client, _ = verified_admin()
    html = get_html(client, plant_url(system.region))

    for panel in ("historical-title", "provider-title"):
        assert f'id="{panel}"' in html
    assert "<dt>Connection</dt>" in html
    assert "<h3>Data collection</h3>" in html
    assert 'value="validate"' not in html
    assert steps(html) == ["Plant sent for approval", "Plant approved"]
    assert_approve_ends_plant_panel(html, "Approve plant")


def assert_stale_approval_refused(
    client: Client, region: Region, post: dict[str, object], message: str
) -> None:
    rows = (
        Region.objects.all(),
        Plant.objects.all(),
        PlantConfiguration.objects.all(),
        SiteBinding.objects.all(),
        CollectionJob.objects.all(),
        AuditEvent.objects.all(),
        OutboundMail.objects.all(),
    )
    before = [list(query.order_by("pk").values()) for query in rows]
    url = plant_url(region)
    response = client.post(url, post)
    assert response.status_code == 400
    assert [list(query.order_by("pk").values()) for query in rows] == before

    html = response.content.decode()
    summary = re.search(r"<section ([^>]*\bdata-error-summary\b[^>]*)>(.*?)</section>", html, re.S)
    assert summary is not None
    assert 'role="alert"' in summary[1]
    assert 'tabindex="-1"' in summary[1]
    assert message in summary[2]
    assert html.count(message) == 1
    assert f'<a href="{url}">Reload plant</a>' in summary[2]
    assert client.get(url).status_code == 200


@pytest.mark.parametrize(
    ("change", "message"), [("move", SETUP_CHANGED), ("reject", STATUS_CHANGED)]
)
def test_site_free_page_refuses_approval_after_the_plant_changes(
    site_free: SiteFree, change: str, message: str
) -> None:
    region = site_free.region
    get_html(site_free.client, plant_url(region))
    post = site_free_approval(region)
    if change == "move":
        correct_location(
            site_free.operator,
            region.pk,
            expected_revision=1,
            latitude=40,
            longitude=36,
            timezone="Europe/Istanbul",
        )
    else:
        decide_review(
            site_free.operator, region.pk, "reject", reason="Confirm the declared address."
        )

    assert_stale_approval_refused(site_free.client, region, post, message)


def test_page_opened_without_a_site_refuses_approval_after_a_replacement_is_saved(
    provider_plant: System,
) -> None:
    system = provider_plant
    region = system.region
    approve_region(system.admin, region.pk, system.binding.pk, NOW)
    correct_location(
        system.admin,
        region.pk,
        expected_revision=1,
        latitude=39,
        longitude=35,
        timezone="Europe/Istanbul",
    )
    region.refresh_from_db()
    client, _ = verified_admin()
    get_html(client, plant_url(region))
    post = site_free_approval(region)
    replacement = configure_binding(
        system.admin,
        region.pk,
        provider_account_id=system.account.pk,
        site_id="replacement",
        capacity_kw=1,
        capacity_semantics_verified=True,
        installation_date=date(2020, 1, 1),
        settings_verification_reference="Verified synthetic site settings",
    )
    assert replacement.region_revision == region.revision

    assert_stale_approval_refused(client, region, post, SETUP_CHANGED)
