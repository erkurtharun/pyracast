from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from pytest_django.fixtures import DjangoAssertNumQueries

from pyracast.plants.models import ForecastSeries, MethodIssue
from tests.support.method_issues import SLOT, VERSION, enroll, neutral_plant
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

METHOD = ForecastSeries.OPEN_BLEND_V2


def test_only_applicable_paid_issues_visible_before_cutoff_are_selected(
    monkeypatch: pytest.MonkeyPatch,
    django_assert_num_queries: DjangoAssertNumQueries,
) -> None:
    from pyracast.plants.issued_forecasts import day_issue, method_day, method_days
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
    assert day_issue(plant.pk, METHOD, tomorrow, known_by=now) == latest
    assert day_issue(plant.pk, METHOD, tomorrow, known_by=good) == latest
    assert day_issue(plant.pk, METHOD, tomorrow, known_by=good - timedelta(seconds=1)) == oldest
    assert day_issue(plant.pk, METHOD, tomorrow, known_by=now, slot_until=early) == oldest
    assert day_issue(plant.pk, METHOD, other_day, known_by=now) == other_latest
    assert day_issue(plant.pk, METHOD, missing_day, known_by=now) is None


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
