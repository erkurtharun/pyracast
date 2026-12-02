from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import pytest
from allauth.mfa.models import Authenticator
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.forecasts.models import CollectionJob, CollectionSchedule
from pyracast.local_time import local_slot
from pyracast.method_forecasts.models import REFUSALS, RetrospectiveRequest
from pyracast.method_forecasts.retrospective import start_retrospective
from pyracast.plants.models import MountingType, Plant, PlantConfiguration, PlantMethodFacts
from pyracast.trash import trash_region
from tests.support.api import verified_admin
from tests.support.concurrency import committed_elsewhere, row_locked_elsewhere
from tests.support.domain import System, make_system
from tests.support.method_issues import enroll, pending_slot
from tests.support.retrospective import DAY, NOW, SLOT, TIMES, held_issue, retrospective_plant
from tests.support.step_up import with_proof
from tests.support.trash_operations import sibling_plant
from tests.support.workspaces import verified_account

pytestmark = pytest.mark.django_db(transaction=True)

FIRST = date(2026, 4, 4)
LAST = date(2026, 11, 30)
REASONS = {
    "too_few_members": ("Weather data missing", "Hava verisi eksik"),
    "missing_hours": ("Weather data missing", "Hava verisi eksik"),
    "short_meter_history": ("Production history too short", "Üretim geçmişi yetersiz"),
    "short_analog_history": ("Production history too short", "Üretim geçmişi yetersiz"),
    "facts_incomplete": ("Plant details missing", "Santral bilgisi eksik"),
    "no_configuration": ("No technical details", "Teknik bilgi yok"),
    "unsupported_mounting": ("Mounting type not supported", "Montaj türü desteklenmiyor"),
    "method_error": ("Calculation error", "Hesaplama hatas\u0131"),
    "attempts_exhausted": ("Attempts failed", "Denemeler başar\u0131s\u0131z"),
}


class Controls(HTMLParser):
    def __init__(self, html: str) -> None:
        super().__init__()
        self.inputs: dict[str, list[dict[str, str | None]]] = {}
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        name = attributes.get("name")
        if tag == "input" and name:
            self.inputs.setdefault(name, []).append(attributes)


def page_url(region_id: int) -> str:
    return reverse("admin:workspace_retrospective", args=(region_id,))


def progress_url(region_id: int) -> str:
    return reverse("admin:workspace_retrospective_progress", args=(region_id,))


def body(
    first: date = DAY, last: date = DAY, times: tuple[str, ...] = TIMES, *, facts: int
) -> dict[str, Any]:
    return {
        "first_day": first.isoformat(),
        "last_day": last.isoformat(),
        "times": times,
        "expected_facts": facts,
    }


def start(
    system: System,
    facts: PlantMethodFacts,
    first: date = DAY,
    last: date = DAY,
    times: tuple[str, ...] = TIMES,
    *,
    now: datetime = NOW,
) -> RetrospectiveRequest:
    return start_retrospective(
        system.admin, facts.plant.region_id, first, last, times, expected_facts=facts.pk, now=now
    )


def finish(request: RetrospectiveRequest, outcome: str = "computed", reason: str = "") -> None:
    request.units.filter(status="pending").update(
        status="done", outcome=outcome, reason=reason, finished_at=NOW
    )
    RetrospectiveRequest.objects.filter(pk=request.pk).update(status="finished", finished_at=NOW)


def one_day(plant: Plant) -> None:
    slot = local_slot(FIRST, TIMES[0], ZoneInfo(plant.region.timezone))
    assert slot is not None
    pending_slot(plant, slot)


def hold_first_day(facts: PlantMethodFacts, clock: str) -> None:
    slot = local_slot(FIRST - timedelta(days=1), clock, ZoneInfo(facts.plant.region.timezone))
    assert slot is not None
    held_issue(facts, day=FIRST, slot=slot)


@pytest.mark.parametrize(
    "role",
    [
        "anonymous",
        "account",
        "workspace_admin",
        "workspace_member",
        "staff",
        "unverified",
        "inactive",
    ],
)
def test_only_verified_platform_administrators_can_open_or_start_a_calculation(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    fragment = progress_url(system.region.pk)
    client = Client()
    if role == "inactive":
        client, actor = verified_admin()
        actor.is_active = False
        actor.save(update_fields=("is_active",))
    elif role in {"account", "workspace_admin", "workspace_member"}:
        actor = verified_account(role, f"{role}@example.com")
        if role == "workspace_admin":
            Membership.objects.filter(tenant=system.tenant, user=system.member).delete()
            Membership.objects.create(tenant=system.tenant, user=actor, role=WorkspaceRole.ADMIN)
        elif role == "workspace_member":
            Membership.objects.create(tenant=system.tenant, user=actor, role=WorkspaceRole.VIEWER)
        client.force_login(actor)
    elif role != "anonymous":
        actor = User.objects.create(username=role, is_staff=True, is_superuser=role == "unverified")
        client.force_login(actor)
    for response in (client.get(url), client.get(fragment), client.post(url, body(facts=facts.pk))):
        assert response.status_code == 302
        assert urlsplit(response["Location"]).path == "/admin/login/"
    assert not RetrospectiveRequest.objects.exists()


def test_start_requires_a_confirmation_within_five_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    client, actor = verified_admin(confirmed=False)
    factor = Authenticator.objects.get(user=actor)
    with_proof(client, actor, "mfa", age=301, reauthenticated=True, type="totp", id=factor.pk)
    selection = f"{url}?first_day={DAY}&last_day={DAY}&times={TIMES[0]}"
    response = client.post(url, body(facts=facts.pk), HTTP_REFERER=selection)
    assert response.status_code == 403
    assert response.templates[0].name == "admin/workspace/confirm.html"
    assert response.context["next"] == selection
    assert not RetrospectiveRequest.objects.exists()
    with_proof(client, actor, "mfa", age=0, reauthenticated=True, type="totp", id=factor.pk)
    assert client.post(url, body(facts=facts.pk)).status_code == 302
    assert RetrospectiveRequest.objects.get().actor_id == actor.pk


@pytest.mark.parametrize("times", [TIMES, TIMES[1:]])
def test_form_offers_the_plant_times_and_defaults_to_one_day(
    monkeypatch: pytest.MonkeyPatch, times: tuple[str, ...]
) -> None:
    system, _, facts = retrospective_plant(monkeypatch, times=times)
    url = page_url(system.region.pk)
    client, _ = verified_admin()
    response = client.get(url)
    assert response.status_code == 200
    html = response.content.decode()
    inputs = Controls(html).inputs
    for name in ("first_day", "last_day"):
        (field,) = inputs[name]
        assert (field["type"], field["min"], field["max"], field["value"]) == (
            "date",
            str(FIRST),
            str(LAST),
            str(LAST),
        )
    assert [field["value"] for field in inputs["times"]] == list(times)
    if len(times) == 1:
        assert inputs["times"][0]["type"] == "hidden"
        assert times[0] in html
    else:
        assert all(field["type"] == "checkbox" for field in inputs["times"])
        assert [field["value"] for field in inputs["times"] if "checked" in field] == [TIMES[1]]
    assert inputs["expected_facts"][0]["value"] == str(facts.pk)
    assert html.count("Calculate and save</button>") == 1
    assert f"Whole period ({FIRST} \u2013 {LAST})" in html
    assert "Update times (plant time, day before)" in html
    assert "Recent calculations" not in html
    assert "Stop" not in html
    assert "0 / 0" not in html
    assert not RetrospectiveRequest.objects.exists()


def test_a_removed_update_time_is_refused_and_the_form_offers_the_remaining_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    client, _ = verified_admin()
    schedule = CollectionSchedule.objects.get(region=system.region)
    schedule.times = [TIMES[0]]
    schedule.save(update_fields=("times",))
    response = client.post(url, body(times=TIMES[1:], facts=facts.pk))
    assert response.status_code == 400
    assert not RetrospectiveRequest.objects.exists()
    html = response.content.decode()
    assert "Choose a valid update time." in html
    assert f"<dd>{TIMES[0]}</dd>" in html
    (hidden,) = Controls(html).inputs["times"]
    assert (hidden["type"], hidden["value"]) == ("hidden", TIMES[0])
    retried = client.post(url, {**body(facts=facts.pk), "times": hidden["value"]})
    assert retried.status_code == 302
    assert RetrospectiveRequest.objects.get().times == [TIMES[0]]


@pytest.mark.parametrize(
    ("query", "first", "last", "selected"),
    [
        ({"first_day": DAY, "last_day": LAST, "times": (TIMES[0],)}, DAY, LAST, TIMES[:1]),
        (
            {"first_day": "bad", "last_day": "2026-12-01", "times": ("10:50",)},
            LAST,
            LAST,
            TIMES[1:],
        ),
        ({"first_day": LAST, "last_day": DAY}, LAST, LAST, TIMES[1:]),
    ],
)
def test_selection_in_the_address_is_validated_and_never_starts_work(
    monkeypatch: pytest.MonkeyPatch,
    query: dict[str, Any],
    first: date,
    last: date,
    selected: tuple[str, ...],
) -> None:
    system, _, _ = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    client, _ = verified_admin()
    response = client.get(url, query)
    assert response.status_code == 200
    inputs = Controls(response.content.decode()).inputs
    assert inputs["first_day"][0]["value"] == str(first)
    assert inputs["last_day"][0]["value"] == str(last)
    assert tuple(field["value"] for field in inputs["times"] if "checked" in field) == selected
    assert not RetrospectiveRequest.objects.exists()


@pytest.mark.parametrize(
    ("case", "selected"),
    [
        ("unsettled", TIMES[1]),
        ("refused", TIMES[0]),
        ("exhausted", TIMES[1]),
        ("all_held", None),
        ("all_settled", TIMES[1]),
    ],
)
def test_default_prefers_the_latest_time_with_results_left_to_calculate(
    monkeypatch: pytest.MonkeyPatch, case: str, selected: str | None
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    one_day(plant)
    if case == "all_held":
        for clock in TIMES:
            hold_first_day(facts, clock)
    elif case != "unsettled":
        if case in {"exhausted", "all_settled"}:
            hold_first_day(facts, TIMES[0])
        request = start(system, facts, FIRST, FIRST, TIMES[1:])
        finish(
            request,
            "not_computed",
            "attempts_exhausted" if case == "exhausted" else "missing_hours",
        )
    client, _ = verified_admin()
    html = client.get(url).content.decode()
    inputs = Controls(html).inputs
    if selected is None:
        assert "No days left to calculate." in html
        assert "first_day" not in inputs
        assert "Calculate and save" not in html
        response = client.post(url, body(FIRST, FIRST, facts=facts.pk))
        assert response.status_code == 302
        assert response["Location"] == url
        assert not RetrospectiveRequest.objects.exists()
    else:
        assert [field["value"] for field in inputs["times"] if "checked" in field] == [selected]


def test_a_region_without_a_calculation_period_opens_an_idle_page() -> None:
    system = make_system()
    url = page_url(system.region.pk)
    client, _ = verified_admin()
    response = client.get(url)
    assert response.status_code == 200
    assert "Nothing can be calculated for this plant." in response.content.decode()
    assert 'data-state="idle"' in client.get(progress_url(system.region.pk)).content.decode()


def test_a_closed_calculation_period_keeps_recent_results_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    saved = start(system, facts)
    finish(saved)
    CollectionSchedule.objects.filter(region=system.region).update(enabled=False)
    client, _ = verified_admin()
    response = client.post(url, body(facts=facts.pk))
    assert response.status_code == 302
    assert response["Location"] == url
    assert list(RetrospectiveRequest.objects.values_list("pk", flat=True)) == [saved.pk]
    page = client.get(response["Location"])
    assert page.status_code == 200
    html = page.content.decode()
    assert "Nothing can be calculated for this plant." in html
    assert "Recent calculations" in html
    assert "first_day" not in Controls(html).inputs


def test_the_calculation_page_names_the_workspace_plant_and_location(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = retrospective_plant(monkeypatch)
    plant.name = "East Ridge Solar"
    plant.save(update_fields=("name",))
    workspace_url = reverse("admin:workspace_tenant", args=(system.tenant.pk,))
    client, _ = verified_admin()
    html = client.get(page_url(system.region.pk)).content.decode()
    lead = html.split('<p class="lead">', 1)[1].split("</p>", 1)[0]
    assert f'<a href="{workspace_url}">{system.tenant.name}</a>' in lead
    assert plant.name in lead
    assert system.region.name in lead


@pytest.mark.parametrize("held", [False, True])
def test_start_saves_the_selection_and_opens_the_result(
    monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    first = DAY - timedelta(days=int(not held))
    if held:
        held_issue(facts)
    client, actor = verified_admin()
    response = client.post(url, body(first, DAY, TIMES[1:], facts=facts.pk))
    request = RetrospectiveRequest.objects.get()
    assert (request.first_day, request.last_day, request.times, request.actor_id) == (
        first,
        DAY,
        [TIMES[1]],
        actor.pk,
    )
    assert request.status == ("finished" if held else "open")
    assert response.status_code == 302
    assert response["Location"] == f"{url}?request={request.pk}"
    html = client.get(response["Location"]).content.decode()
    assert ("The selected results are already saved." if held else "Calculation queued.") in html
    assert f'data-state="{request.status}"' in html
    assert f"request={request.pk}" in html


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("reversed", "The last forecast day must not be before the first."),
        ("outside", "Choose days between"),
        ("empty", "Choose at least one update time."),
        ("foreign", "Choose a valid update time."),
        ("duplicate", "Choose a valid update time."),
        ("large", "With these times, choose up to 500 days."),
        ("clock_change", "This time does not occur on the chosen day. Choose another day or time."),
        ("stale", "Plant details changed. Check your selection."),
    ],
)
def test_a_refused_selection_saves_no_request(
    monkeypatch: pytest.MonkeyPatch, problem: str, message: str
) -> None:
    schedule = ("02:30", TIMES[1]) if problem == "clock_change" else TIMES
    system, plant, facts = retrospective_plant(monkeypatch, times=schedule)
    url = page_url(system.region.pk)
    selection = body(facts=facts.pk)
    if problem == "reversed":
        selection["last_day"] = str(DAY - timedelta(days=1))
    elif problem == "outside":
        selection["first_day"] = str(FIRST - timedelta(days=1))
    elif problem == "empty":
        selection["times"] = ()
    elif problem == "foreign":
        selection["times"] = ("10:50",)
    elif problem == "duplicate":
        selection["times"] = (TIMES[0], TIMES[0])
    elif problem == "large":
        from pyracast.platform_admin import retrospective

        last = FIRST + timedelta(days=500)
        later = datetime.combine(last + timedelta(days=1), NOW.timetz())
        pending_slot(plant, later)
        monkeypatch.setattr(retrospective, "timezone", SimpleNamespace(now=lambda: later))
        selection = body(FIRST, last, facts=facts.pk)
    elif problem == "clock_change":
        system.region.timezone = system.binding.timezone = "Australia/Sydney"
        system.region.save(update_fields=("timezone",))
        system.binding.save(update_fields=("timezone",))
        day = date(2026, 10, 5)
        selection = body(day, day, schedule[:1], facts=facts.pk)
    else:
        selection = body(DAY, DAY, TIMES[:1], facts=facts.pk)
        facts = PlantMethodFacts.objects.create(
            plant=plant,
            revision=2,
            altitude_m=facts.altitude_m,
            history_from=facts.history_from,
            facts=facts.facts,
            actor=system.admin,
            recorded_at=NOW,
            reason="Update technical details",
        )
    client, _ = verified_admin()
    response = client.post(url, selection)
    assert response.status_code == 400
    html = response.content.decode()
    assert message in html
    assert not RetrospectiveRequest.objects.exists()
    if problem == "stale":
        inputs = Controls(html).inputs
        assert inputs["first_day"][0]["value"] == str(DAY)
        assert inputs["last_day"][0]["value"] == str(DAY)
        assert inputs["expected_facts"][0]["value"] == str(facts.pk)
        assert [field["value"] for field in inputs["times"] if "checked" in field] == [TIMES[0]]


@pytest.mark.parametrize(
    ("language", "message"),
    [
        ("en", "With these times, choose up to 1 day."),
        ("tr", "Bu saatlerle en çok 1 gün seçebilirsiniz."),
    ],
)
def test_a_one_day_limit_uses_the_singular_message(
    monkeypatch: pytest.MonkeyPatch, language: str, message: str
) -> None:
    from pyracast.platform_admin import retrospective

    system, _, facts = retrospective_plant(monkeypatch)
    monkeypatch.setattr(retrospective, "MAX_UNITS", 1)
    client, _ = verified_admin()
    response = client.post(
        page_url(system.region.pk),
        body(DAY - timedelta(days=1), DAY, TIMES[:1], facts=facts.pk),
        HTTP_ACCEPT_LANGUAGE=language,
    )
    assert response.status_code == 400
    assert message in response.content.decode()
    assert not RetrospectiveRequest.objects.exists()


def test_a_busy_plant_returns_to_the_selection_without_saving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    client, _ = verified_admin()
    selection = f"{url}?first_day={DAY}&last_day={DAY}&times={TIMES[0]}"
    with row_locked_elsewhere(Plant, plant.pk):
        response = client.post(url, body(times=TIMES[:1], facts=facts.pk), HTTP_REFERER=selection)
    assert response.status_code == 302
    assert response["Location"] == selection
    assert not RetrospectiveRequest.objects.exists()
    html = client.get(selection).content.decode()
    assert "nothing was saved" in html
    assert Controls(html).inputs["first_day"][0]["value"] == str(DAY)


@pytest.mark.parametrize("change", ["disable_collection", "trash"])
def test_start_rechecks_the_plant_when_its_availability_changes_during_submission(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    from pyracast.method_forecasts import retrospective
    from pyracast.method_forecasts.runtime import lock_plant

    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)

    def change_availability() -> None:
        if change == "trash":
            trash_region(system.member, system.tenant.pk, system.region.pk)
        else:
            CollectionSchedule.objects.filter(region=system.region).update(enabled=False)

    def lock(
        tenant_id: int, region_id: int, plant_id: int, *, nowait: bool = False
    ) -> Plant | None:
        committed_elsewhere(change_availability)
        return lock_plant(tenant_id, region_id, plant_id, nowait=nowait)

    monkeypatch.setattr(retrospective, "lock_plant", lock)
    client, _ = verified_admin()
    response = client.post(url, body(facts=facts.pk))
    assert response.status_code == (404 if change == "trash" else 400)
    assert not RetrospectiveRequest.objects.exists()
    if change == "disable_collection":
        assert "Choose another date." in response.content.decode()


@pytest.mark.parametrize("reversed_days", [False, True])
def test_starting_again_opens_the_running_calculation(
    monkeypatch: pytest.MonkeyPatch, reversed_days: bool
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    request = start(system, facts)
    client, _ = verified_admin()
    last = DAY - timedelta(days=int(reversed_days))
    response = client.post(f"{url}?request={request.pk}", body(last=last, facts=facts.pk))
    assert response.status_code == 302
    assert response["Location"] == url
    assert list(RetrospectiveRequest.objects.values_list("pk", flat=True)) == [request.pk]
    html = client.get(response["Location"]).content.decode()
    assert "A calculation is in progress for this plant." in html
    assert f"request={request.pk}" in html
    assert "first_day" not in Controls(html).inputs


def test_a_calculation_started_during_submission_opens_the_running_calculation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.platform_admin import retrospective

    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)

    def start_after_snapshot(
        actor: User,
        region_id: int,
        first: date,
        last: date,
        times: tuple[str, ...],
        *,
        expected_facts: int,
        now: datetime,
    ) -> RetrospectiveRequest:
        start(system, facts)
        return start_retrospective(
            actor, region_id, first, last, times, expected_facts=expected_facts, now=now
        )

    monkeypatch.setattr(retrospective, "start_retrospective", start_after_snapshot)
    client, _ = verified_admin()
    response = client.post(url, body(facts=facts.pk))
    assert response.status_code == 302
    assert response["Location"] == url
    assert RetrospectiveRequest.objects.get().actor_id == system.admin.pk
    assert "A calculation is in progress for this plant." in client.get(url).content.decode()


def test_calculation_urls_do_not_expose_trashed_plants_or_other_plants_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    fragment = progress_url(system.region.pk)
    request = start(system, facts)
    other = sibling_plant(system)
    client, _ = verified_admin()
    for endpoint in (page_url(other.region_id), progress_url(other.region_id)):
        assert client.get(endpoint, {"request": request.pk}).status_code == 404
    for endpoint in (url, fragment):
        for unknown in (0, request.pk + 1, "unknown", 10**30):
            assert client.get(endpoint, {"request": unknown}).status_code == 404
    trash_region(system.member, system.tenant.pk, system.region.pk)
    assert client.get(url).status_code == 404
    assert client.get(fragment).status_code == 404
    assert client.post(url, body(facts=facts.pk)).status_code == 404


def test_a_running_calculation_shows_stored_progress_and_keeps_its_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    fragment = progress_url(system.region.pk)
    held_issue(facts)
    request = start(system, facts, DAY - timedelta(days=1), DAY)
    request.units.filter(slot_at=SLOT - timedelta(days=1)).update(
        status="done", outcome="computed", finished_at=NOW
    )
    other = sibling_plant(system)
    assert other.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=other.current_configuration_id).update(
        mounting_type=MountingType.TRACKING
    )
    other.refresh_from_db()
    other_facts = enroll(system, other, monkeypatch, at=NOW)
    other_binding = other.region.approved_binding
    assert other_binding is not None
    CollectionJob.objects.create(
        binding=other_binding,
        scheduled_for=NOW,
        available_at=NOW,
        target_date=NOW.date() + timedelta(days=1),
    )
    CollectionSchedule.objects.update_or_create(
        region=other.region, defaults={"times": list(TIMES), "enabled": True, "effective_from": NOW}
    )
    another = start(system, other_facts, times=TIMES[:1])
    client, _ = verified_admin()
    query = {"request": request.pk}
    page = client.get(url, query).content.decode()
    html = client.get(fragment, query).content.decode()
    assert "data-retrospective-progress" in html
    assert "<html" not in html
    assert html.strip() in page
    assert 'data-state="open"' in html
    assert 'value="2"' in html
    assert 'max="4"' in html
    assert 'aria-label="Calculation progress"' in html
    assert "2 / 4" in html
    assert "Calculated 1" in html
    assert "Already saved 1" in html
    assert "Not calculated 0" in html
    assert f"Started by {system.admin.username} · " in html
    assert "Calculate and save" not in page
    assert 'name="first_day"' not in page
    assert (
        page.index("data-retrospective-announcement")
        < page.index("data-retrospective-refresh-error")
        < page.index("data-retrospective-progress")
    )
    notice = page[: page.index("data-retrospective-refresh-error")].rsplit("<p", 1)[1]
    assert "role=" not in notice
    assert f"request={request.pk}" in html
    assert f"request={another.pk}" not in html
    assert client.post(fragment).status_code == 405


def test_results_are_grouped_by_newest_day_and_latest_update_on_pages_of_twenty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch, times=(*TIMES, "10:50"))
    url = page_url(system.region.pk)
    fragment = progress_url(system.region.pk)
    held_issue(facts, inputs={"energy_mwh": 86243.125})
    request = start(system, facts, DAY - timedelta(days=14), DAY, (*TIMES, "10:50"))
    refused = list(
        request.units.filter(outcome="").order_by("slot_at").values_list("pk", flat=True)[:3]
    )
    request.units.filter(pk__in=refused).update(
        status="done", outcome="not_computed", reason="missing_hours", finished_at=NOW
    )
    finish(request)
    client, _ = verified_admin()
    expected = [
        (DAY - timedelta(days=offset), clock)
        for offset in range(15)
        for clock in ("10:50", "09:50", "08:50")
    ]
    for number, size in enumerate((20, 20, 5), 1):
        response = client.get(fragment, {"request": request.pk, "page": number})
        assert response.status_code == 200
        html = response.content.decode()
        rows = expected[(number - 1) * 20 : number * 20]
        assert len(rows) == size
        cursor = html.index("Started by")
        previous = None
        for day, clock in rows:
            if day != previous:
                cursor = html.index(f">{day}</h3>", cursor) + 1
            cursor = html.index(f">{clock}</", cursor) + 1
            previous = day
        assert html.count("</h3>") == len({day for day, _ in rows})
    failed = client.get(fragment, {"request": request.pk, "failed": 1}).content.decode()
    all_results = client.get(fragment, {"request": request.pk}).content.decode()
    assert "Not calculated (3)" in all_results
    assert "All results" in failed
    assert failed.count("Weather data missing") == 3
    assert failed.index("Not calculated (3)") < failed.index("All results") < failed.index("</h3>")
    assert '<ul class="rows rows--tight">' in all_results
    for html in (client.get(url).content.decode(), all_results, failed):
        for marker in ("MWh", " MW", "86243.125", "energy_mwh"):
            assert marker not in html


def test_a_failed_only_result_with_no_failures_offers_all_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    request = start(system, facts)
    finish(request)
    url = page_url(system.region.pk)
    client, _ = verified_admin()
    response = client.get(url, {"request": request.pk, "failed": 1})
    assert response.status_code == 200
    html = response.content.decode()
    assert "Not calculated (0)" in html
    assert f'href="{url}?request={request.pk}&amp;page=1">All results</a>' in html


@pytest.mark.parametrize("language", ["en", "tr"])
def test_each_calculation_reason_has_a_label_and_missing_data_shows_no_value(
    monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    fragment = progress_url(system.region.pk)
    assert set(REASONS) == {reason for reason, _ in REFUSALS}
    request = start(system, facts, DAY - timedelta(days=4), DAY)
    for unit, (reason, _) in zip(request.units.order_by("slot_at"), REFUSALS, strict=False):
        request.units.filter(pk=unit.pk).update(
            status="done", outcome="not_computed", reason=reason, finished_at=NOW
        )
    client, _ = verified_admin()
    for endpoint in (url, fragment):
        html = client.get(endpoint, HTTP_ACCEPT_LANGUAGE=language).content.decode()
        for reason, labels in REASONS.items():
            assert labels[language == "tr"] in html
            assert reason not in html


def test_recent_calculations_show_only_the_ten_newest_and_keep_results_above_the_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    requests: list[RetrospectiveRequest] = []
    for days in range(11, 0, -1):
        day = DAY - timedelta(days=days)
        request = start(system, facts, day, day, TIMES[:1], now=NOW - timedelta(days=days))
        finish(request)
        requests.append(request)
    client, _ = verified_admin()
    html = client.get(url).content.decode()
    assert 'data-state="finished"' in html
    assert (
        html.index("Calculated 1")
        < html.index("Calculate and save")
        < html.index("Recent calculations")
    )
    assert "Not calculated (" not in html
    recent = html.split("Recent calculations", 1)[1]
    assert '<ul class="rows">' in recent
    assert recent.count('aria-current="page"') == 1
    assert f'href="?request={requests[-1].pk}" aria-current="page"' in recent
    indexes = []
    for request in reversed(requests[1:]):
        index = recent.index(f'?request={request.pk}"')
        indexes.append(index)
        assert str(request.first_day) in recent[index:]
    assert indexes == sorted(indexes)
    assert f'?request={requests[0].pk}"' not in recent


def test_progress_reads_only_one_page_even_for_a_large_calculation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    page_url(system.region.pk)
    fragment = progress_url(system.region.pk)
    small = start(system, facts, DAY - timedelta(days=2), DAY, TIMES[:1])
    finish(small)
    large = start(system, facts, DAY - timedelta(days=149), DAY)
    finish(large)
    client, _ = verified_admin()
    assert client.get(fragment).status_code == 200
    counts = []
    for request in (small, large):
        with CaptureQueriesContext(connection) as queries:
            response = client.get(fragment, {"request": request.pk})
            assert response.status_code == 200
        counts.append(len(queries))
        unit_queries = [
            query["sql"]
            for query in queries.captured_queries
            if 'FROM "method_forecasts_retrospectiveunit"' in query["sql"]
        ]
        assert any("LIMIT " in sql for sql in unit_queries)
        if request == large:
            assert any("LIMIT 20" in sql for sql in unit_queries)
    assert counts[0] == counts[1]


@pytest.mark.parametrize("availability", ["period", "history", "neither"])
def test_the_plant_links_to_past_calculations_when_days_or_results_exist(
    monkeypatch: pytest.MonkeyPatch, availability: str
) -> None:
    if availability == "neither":
        system = make_system()
    else:
        system, _, facts = retrospective_plant(monkeypatch)
        if availability == "history":
            finish(start(system, facts))
            CollectionSchedule.objects.filter(region=system.region).update(enabled=False)
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(system.region.pk,))
    html = client.get(url).content.decode()
    assert ("Past-day calculation</a>" in html) == (availability != "neither")
    if availability != "neither":
        assert html.index("Historical Solcast data") < html.index("Past-day calculation</a>")


def test_the_form_and_day_results_use_turkish_console_wording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    fragment = progress_url(system.region.pk)
    client, _ = verified_admin()
    form = client.get(url, HTTP_ACCEPT_LANGUAGE="tr").content.decode()
    for text in (
        "Geriye dönük hesap",
        "İlk tahmin günü",
        "Son tahmin günü",
        "Hesapla ve kaydet",
        f"Tüm dönem ({FIRST} \u2013 {LAST})",
        "Güncelleme saatleri (santral saati, önceki gün)",
    ):
        assert text in form
    held_issue(facts)
    request = start(system, facts, DAY - timedelta(days=1), DAY)
    for outcome, slot, reason in (
        ("computed", SLOT - timedelta(days=1), ""),
        ("not_computed", SLOT - timedelta(hours=1), "missing_hours"),
    ):
        request.units.filter(slot_at=slot).update(
            status="done", outcome=outcome, reason=reason, finished_at=NOW
        )
    for endpoint in (url, fragment):
        html = client.get(endpoint, HTTP_ACCEPT_LANGUAGE="tr").content.decode()
        assert html.count("Hesaplanan 1 · Zaten kay\u0131tl\u0131 1 · Hesaplanamayan 1") == (
            2 if endpoint == url else 1
        )
        for text in ("Hesapland\u0131", "Hesaplanamad\u0131", "Bekliyor", "Hava verisi eksik"):
            assert text in html
