import json
from datetime import UTC, date, datetime, timedelta
from io import StringIO

import pytest
from django.conf import LazySettings
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from pyracast.forecast_method.contract import MethodInput
from pyracast.metering.models import EpiasCollectionJob
from pyracast.method_forecasts.models import RetrospectiveRequest
from pyracast.method_forecasts.retrospective import computable_period
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.plants.models import MethodIssue
from tests.support.api import verified_admin
from tests.support.method_issues import (
    fake_version,
    pending_slot,
    recorded_access,
    weather_transport,
)
from tests.support.plant_capacity import (
    FIRST,
    FUTURE,
    HISTORY,
    MORNING,
    SECOND,
    STEP,
    TODAY,
    CapacitySite,
    make_capacity_site,
    period,
    record_facts,
)
from tests.support.plant_capacity import (
    capacity_site as capacity_site,
)
from tests.support.retrospective import held_run

pytestmark = pytest.mark.django_db(transaction=True)


def deliver(site: CapacitySite, slot: datetime) -> list[MethodIssue]:
    deliver_method_issue(pending_slot(site.plant, slot).pk)
    return list(
        MethodIssue.objects.filter(plant=site.plant, reference_at=slot).order_by("target_date")
    )


def test_each_issued_day_uses_the_capacity_list_held_at_the_slot(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    later = period(TODAY + timedelta(days=1), 105, 140)
    site = make_capacity_site(monkeypatch, [FIRST, SECOND, later])
    save_started = MORNING - timedelta(seconds=1)
    recorded = MORNING + timedelta(seconds=1)
    monkeypatch.setattr(timezone, "now", lambda: save_started)
    record_facts(
        site.system,
        site.plant,
        [FIRST, SECOND, period(TODAY + timedelta(days=1), 110, 150)],
        revision=2,
        recorded_at=recorded,
    )
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    weather_transport(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: recorded)
    saved = deliver(site, MORNING)
    assert [(row.target_date, row.status) for row in saved] == [
        (TODAY + timedelta(days=offset), "issued") for offset in range(3)
    ]
    for row, expected in zip(saved, (SECOND, later, later), strict=True):
        assert row.payloads is not None
        for payload in row.payloads.values():
            assert payload["configuration"]["export_limit_mw"] == payload["limit_mw"]
            assert payload["limit_mw"] == expected["export_limit_mw"]
            assert payload["configuration"]["dc_capacity_mw"] == expected["dc_capacity_mw"]
    assert [row.capacity.revision for row in saved] == [1, 1, 1]


def issued_answers(site: CapacitySite) -> list[bytes]:
    target = (TODAY + timedelta(days=1)).isoformat()
    queries = [
        ("forecast", {"date": target, "resolution_minutes": "30"}),
        ("forecast", {"date": target, "resolution_minutes": "60"}),
        ("days", {}),
        ("performance", {}),
        (
            "performance",
            {
                "start_date": (TODAY - timedelta(days=7)).isoformat(),
                "end_date": (TODAY - timedelta(days=1)).isoformat(),
            },
        ),
    ]
    answers = []
    for endpoint, query in queries:
        response = site.client.get(f"{site.plant_url}{endpoint}/", query)
        assert response.status_code == 200, response.content
        answers.append(response.content)
    return answers


def test_capacity_correction_preserves_issued_figures_and_recorded_input_digests(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    site = capacity_site
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    weather_transport(monkeypatch)
    issued = deliver(site, MORNING)
    assert len(issued) == 3
    before = issued_answers(site)
    response = site.save("correct", entry=2, **(SECOND | {"dc_capacity_mw": 131}))
    assert response.status_code == 200, response.content
    assert issued_answers(site) == before
    report = StringIO()
    call_command(
        "forecast_method_status",
        "--username",
        site.system.admin.username,
        "--plant-id",
        str(site.plant.pk),
        "--export-inputs",
        MORNING.isoformat(),
        stdout=report,
    )
    assert json.loads(report.getvalue())["digests_equal"] is True


def test_earlier_capacity_unlocks_already_held_history(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    site = make_capacity_site(monkeypatch, [SECOND])
    recorded_access(monkeypatch, settings)
    calls = fake_version(monkeypatch)
    requests = weather_transport(monkeypatch)
    early_hour = datetime.combine(HISTORY, datetime.min.time(), UTC)
    late_hour = datetime.combine(STEP, datetime.min.time(), UTC)
    held_run(early_hour, fetched_at=early_hour + timedelta(days=4), fixed=True)
    held_run(late_hour, fetched_at=late_hour + timedelta(days=4), fixed=True)
    window = computable_period(site.plant, MORNING)
    assert window is not None
    assert window.first == date(2026, 5, 7)
    assert all(row.status == "issued" for row in deliver(site, MORNING))

    def history_from(inputs: list[MethodInput]) -> date:
        return min(run.day for call in inputs for run in call.history)

    assert history_from(calls) == STEP
    count = EpiasCollectionJob.objects.count()
    requests.clear()
    response = site.save("add", **period(HISTORY, 93.01, 121.08))
    assert response.status_code == 200, response.content
    assert not requests
    assert EpiasCollectionJob.objects.count() == count
    next_slot = MORNING + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: next_slot)
    calls.clear()
    assert all(row.status == "issued" for row in deliver(site, next_slot))
    assert history_from(calls) == HISTORY


def test_retrospective_form_refuses_a_capacity_list_edited_since_it_opened(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    operator, _ = verified_admin()
    url = reverse("admin:workspace_retrospective", args=(site.system.region.pk,))
    page = operator.get(url)
    assert page.status_code == 200, page.content
    assert b'name="expected_capacity"' in page.content
    expected = page.context["form"]["expected_capacity"].value()
    day = date(2026, 11, 24).isoformat()
    saved = site.save("add", **FUTURE)
    assert saved.status_code == 200, saved.content
    response = operator.post(
        url,
        {
            "expected_facts": site.facts.pk,
            "expected_capacity": expected,
            "first_day": day,
            "last_day": day,
        },
    )
    assert response.status_code == 409, response.content
    assert not RetrospectiveRequest.objects.filter(plant=site.plant).exists()
