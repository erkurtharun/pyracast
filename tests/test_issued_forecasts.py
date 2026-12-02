from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from pytest_django.fixtures import DjangoAssertNumQueries

from pyracast.plants.models import ForecastSeries, MethodIssue, MethodIssueOrigin
from tests.support.method_issues import SLOT, VERSION, enroll, neutral_plant
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

METHOD = ForecastSeries.OPEN_BLEND_V2


def test_only_applicable_paid_issues_visible_before_cutoff_are_selected(
    monkeypatch: pytest.MonkeyPatch,
    django_assert_num_queries: DjangoAssertNumQueries,
) -> None:
    from pyracast.plants.issued_forecasts import method_day, method_days
    from pyracast.plants.models import PublishedSeries

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    today = SLOT.astimezone(ZoneInfo(system.region.timezone)).date()
    tomorrow, other_day, missing_day = (today + timedelta(days=offset) for offset in (1, 2, 3))
    now = SLOT + timedelta(hours=5)
    cutoff = now + timedelta(hours=1)
    early, good, free, failed, cutoff_slot = (SLOT + timedelta(hours=offset) for offset in range(5))
    with django_assert_num_queries(1):
        assert method_days(plant.pk, today, missing_day, now) == {}
    with django_assert_num_queries(1):
        assert method_day(plant.pk, today, now) is None

    PublishedSeries.objects.create(
        plant=plant,
        series=METHOD,
        first_day=tomorrow,
        recorded_at=SLOT,
        actor=system.admin,
        reason="Use the new series",
    )
    data = {
        "plant": plant,
        "facts": facts,
        "configuration_id": plant.current_configuration_id,
        "version": VERSION,
        "target_date": tomorrow,
        "cutoff_at": cutoff,
    }
    payload: dict[str, object] = {"payloads": {}, "outage_scenarios": {}, "steps": []}
    oldest = MethodIssue.objects.create(
        **data,
        **payload,
        slot_at=early,
        issued_at=early,
        mode="paid",
        status="issued",
    )
    latest = MethodIssue.objects.create(
        **data,
        **payload,
        slot_at=good,
        issued_at=good,
        mode="paid",
        status="issued",
    )
    MethodIssue.objects.create(
        **data,
        **payload,
        slot_at=free,
        issued_at=free,
        mode="free",
        status="issued",
    )
    MethodIssue.objects.create(
        **data,
        slot_at=failed,
        issued_at=failed,
        mode="paid",
        status="too_few_members",
    )
    MethodIssue.objects.create(
        **data,
        **payload,
        slot_at=cutoff_slot,
        issued_at=cutoff,
        mode="paid",
        status="issued",
    )
    sibling = sibling_plant(system)
    sibling_facts = enroll(system, sibling, monkeypatch)
    PublishedSeries.objects.create(
        plant=sibling,
        series=METHOD,
        first_day=tomorrow,
        recorded_at=SLOT,
        actor=system.admin,
        reason="Use the method series for the second plant",
    )
    sibling_slot = good + timedelta(minutes=30)
    MethodIssue.objects.create(
        **(
            data
            | {
                "plant": sibling,
                "facts": sibling_facts,
                "configuration_id": sibling.current_configuration_id,
            }
        ),
        **payload,
        slot_at=sibling_slot,
        issued_at=sibling_slot,
        mode="paid",
        status="issued",
    )
    MethodIssue.objects.create(
        **(data | {"target_date": other_day}),
        **payload,
        slot_at=early,
        issued_at=failed,
        mode="paid",
        status="issued",
    )
    other_latest = MethodIssue.objects.create(
        **(data | {"target_date": other_day}),
        **payload,
        slot_at=good,
        issued_at=good,
        mode="paid",
        status="issued",
    )
    with django_assert_num_queries(2):
        days = method_days(plant.pk, today, missing_day, cutoff + timedelta(seconds=1))
        assert set(days) == {tomorrow, other_day, missing_day}
        assert days[tomorrow].series is METHOD
        selected = days[tomorrow].issue
        assert selected == latest
        assert selected is not None
        configuration = selected.configuration
        assert configuration is not None
        assert configuration.binding.pk == system.binding.pk
        assert days[other_day].series is METHOD
        assert days[other_day].issue == other_latest
        assert days[missing_day].series is METHOD
        assert days[missing_day].issue is None
    assert method_day(plant.pk, tomorrow, now) == days[tomorrow]
    assert method_day(plant.pk, other_day, now) == days[other_day]
    assert method_day(plant.pk, today, now) is None
    assert method_day(plant.pk, missing_day, now) == days[missing_day]
    with django_assert_num_queries(2):
        earlier_days = method_days(plant.pk, today, other_day, good - timedelta(seconds=1))
    assert earlier_days[tomorrow].issue == oldest


def test_issued_days_selects_newest_visible_live_issue_per_day_in_one_query(
    monkeypatch: pytest.MonkeyPatch, django_assert_num_queries: DjangoAssertNumQueries
) -> None:
    from pyracast.plants import issued_forecasts
    from pyracast.plants.issued_forecasts import issued_days
    from pyracast.plants.models import PublishedSeries
    from tests.support.method_email import issue

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    first = SLOT.astimezone(ZoneInfo(system.region.timezone)).date() + timedelta(days=1)
    second, missing = (first + timedelta(days=offset) for offset in (1, 2))
    older_slot = SLOT
    new_slot = SLOT + timedelta(hours=2)
    newer_slot = SLOT + timedelta(hours=3)
    late_slot = SLOT + timedelta(days=2)
    older = issue(facts, first, older_slot, 20)
    latest = issue(facts, first, new_slot, 40, delay=timedelta(minutes=7))
    issue(facts, first, newer_slot, 80, mode="free")
    issue(facts, first, newer_slot + timedelta(hours=1), 80, status="too_few_members")
    after_cutoff = issue(facts, first, late_slot, 70)
    original_second = issue(facts, second, older_slot, 30, delay=timedelta(hours=5))
    newer_second = issue(facts, second, new_slot, 50)
    assert original_second.issued_at > newer_second.issued_at
    from django.test import Client

    from tests.support.series_reads import SeriesReads

    read = SeriesReads(system, plant, facts, Client())
    from tests.support.series_reads import local_day

    retrospective = read.retrospective(
        (second - local_day(0)).days, time(9, 50), calculated_at=late_slot + timedelta(days=1)
    )
    assert retrospective.origin == MethodIssueOrigin.RETROSPECTIVE

    def selected(known_by: datetime, slot_until: datetime | None = None) -> dict[date, MethodIssue]:
        with django_assert_num_queries(1):
            return {
                day: row.issue
                for day, row in issued_days(
                    plant.pk, first, missing, known_by=known_by, slot_until=slot_until
                ).items()
            }

    assert after_cutoff.issued_at >= after_cutoff.cutoff_at
    assert selected(latest.issued_at - timedelta(seconds=1)) == {first: older, second: newer_second}
    assert selected(latest.issued_at) == {first: latest, second: newer_second}
    assert selected(late_slot, older_slot) == {first: older, second: original_second}
    expected = {first: after_cutoff, second: newer_second}
    assert selected(retrospective.issued_at) == expected
    PublishedSeries.objects.create(
        plant=plant,
        series=METHOD,
        first_day=first,
        recorded_at=SLOT,
        actor=system.admin,
        reason="Use the method forecast",
    )
    assert issued_forecasts.method_days(plant.pk, first, second, late_slot)[first].issue == latest
    PublishedSeries.objects.create(
        plant=plant,
        series=ForecastSeries.SOLCAST,
        first_day=first,
        recorded_at=late_slot,
        actor=system.admin,
        reason="Use the regional forecast",
    )
    assert selected(retrospective.issued_at) == expected


def test_staleness_stops_at_the_cutoff_and_begins_strictly_after_twenty_four_hours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.issued_forecasts import issue_is_stale

    _, plant = neutral_plant(monkeypatch)
    boundary = SLOT + timedelta(days=1)
    after = boundary + timedelta(seconds=1)
    row = MethodIssue(plant=plant, issued_at=SLOT, cutoff_at=after)
    assert not issue_is_stale(row, boundary)
    assert issue_is_stale(row, after)
    row.cutoff_at = boundary
    assert not issue_is_stale(row, after)
