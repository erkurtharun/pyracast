import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from io import StringIO
from threading import Event

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connections, transaction
from django.utils import timezone

from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.preparation import prepare_delivery
from pyracast.plants.models import MethodIssue, Plant, PlantMethodFacts
from tests.support.domain import System
from tests.support.method_issues import VERSION, enroll, neutral_plant, pending_slot
from tests.support.notification_report_data import report_delivery
from tests.support.notifications import SLOT

pytestmark = pytest.mark.django_db(transaction=True)


def publish(
    plant: Plant,
    username: str,
    series: str = VERSION,
    *flags: str,
    reason: str = " Change the series ",
) -> dict[str, object]:
    output = StringIO()
    call_command(
        "publish_forecast_series",
        "--username",
        username,
        "--plant-id",
        str(plant.pk),
        "--series",
        series,
        "--reason",
        reason,
        *flags,
        stdout=output,
    )
    result = json.loads(output.getvalue())
    assert isinstance(result, dict)
    return result


def issue(
    plant: Plant,
    facts: PlantMethodFacts,
    slot: datetime,
    day: date,
    *,
    mode: str = "paid",
    issued: bool = True,
) -> None:
    MethodIssue.objects.create(
        plant=plant,
        configuration_id=plant.current_configuration_id,
        facts=facts,
        version=VERSION,
        slot_at=slot,
        issued_at=slot,
        target_date=day,
        cutoff_at=slot + timedelta(days=1),
        mode=mode,
        status="issued" if issued else "too_few_members",
        payloads={"60": {"energy_mwh": 42.0}} if issued else None,
        outage_scenarios={} if issued else None,
        steps=[] if issued else None,
    )


def pair(plant: Plant, facts: PlantMethodFacts, slot: datetime, *, mode: str = "paid") -> None:
    for offset in (1, 2):
        issue(plant, facts, slot, slot.date() + timedelta(days=offset), mode=mode)


@pytest.fixture
def publishing_plant(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant]:
    from pyracast.plants.published_series import published_series

    system, plant = neutral_plant(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    assert published_series(plant.pk, SLOT.date()) == "solcast"
    return system, plant


@pytest.mark.parametrize("prepared", [False, True], ids=["before-preparation", "after-preparation"])
def test_publication_starts_after_the_last_prepared_tomorrow(
    monkeypatch: pytest.MonkeyPatch,
    prepared: bool,
) -> None:
    from pyracast.plants.models import PublishedSeries

    system, plant, delivery = report_delivery(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    facts = enroll(system, plant, monkeypatch, at=SLOT - timedelta(days=1))
    pending_slot(plant, SLOT - timedelta(hours=1))
    pair(plant, facts, SLOT - timedelta(hours=1))
    pending_slot(plant, SLOT)
    if prepared:
        assert prepare_delivery(delivery, SLOT)
        assert NotificationDelivery.objects.filter(
            pk=delivery.pk, prepared_at__isnull=False
        ).exists()
        NotificationDelivery.objects.filter(pk=delivery.pk).update(prepared_message=None)
    first_day = SLOT.date() + timedelta(days=2 if prepared else 1)

    result = publish(plant, system.admin.username)
    row = PublishedSeries.objects.get(plant=plant)
    assert (row.actor_id, row.first_day, row.series, row.reason, row.recorded_at) == (
        system.admin.pk,
        first_day,
        VERSION,
        "Change the series",
        SLOT,
    )
    assert result["first_day"] == first_day.isoformat()
    assert result["previous_series"] == "solcast"
    assert result["id"] == row.pk

    output = StringIO()
    call_command(
        "forecast_method_status",
        "--username",
        system.admin.username,
        "--plant-id",
        str(plant.pk),
        stdout=output,
    )
    status = json.loads(output.getvalue())
    assert status["published_series"] == {
        day.isoformat(): VERSION if day >= first_day else "solcast"
        for day in (SLOT.date() + timedelta(days=offset) for offset in range(3))
    }
    assert status["publication_history"] == [
        {key: value for key, value in result.items() if key != "previous_series"}
    ]


@pytest.mark.parametrize("condition", ["absent", "free", "split", "failed", "older"])
def test_method_publication_requires_both_paid_days_from_one_recent_slot(
    monkeypatch: pytest.MonkeyPatch,
    publishing_plant: tuple[System, Plant],
    condition: str,
) -> None:
    from pyracast.plants.models import PublishedSeries

    system, plant = publishing_plant
    facts = enroll(system, plant, monkeypatch, at=SLOT - timedelta(days=2))
    older, earlier = (SLOT - timedelta(hours=hours) for hours in (2, 1))
    for slot in (older, earlier, SLOT):
        pending_slot(plant, slot)
    tomorrow, after = (SLOT.date() + timedelta(days=offset) for offset in (1, 2))
    if condition == "free":
        pair(plant, facts, SLOT, mode="free")
    if condition == "split":
        issue(plant, facts, earlier, tomorrow)
        issue(plant, facts, SLOT, after)
    if condition == "failed":
        issue(plant, facts, SLOT, tomorrow)
        issue(plant, facts, SLOT, after, issued=False)
    if condition == "older":
        pair(plant, facts, older)

    with pytest.raises(CommandError, match="paid") as refused:
        publish(plant, system.admin.username)
    assert refused.value.returncode == 1
    assert not PublishedSeries.objects.filter(plant=plant).exists()


def test_only_a_platform_administrator_can_publish_and_now_is_for_rollback(
    publishing_plant: tuple[System, Plant],
) -> None:
    system, plant = publishing_plant
    with pytest.raises(CommandError, match="platform administrator") as refused:
        publish(plant, system.member.username)
    assert refused.value.returncode == 2
    with pytest.raises(CommandError, match="rollback") as invalid:
        publish(plant, system.admin.username, VERSION, "--now")
    assert invalid.value.returncode == 2
    with pytest.raises(CommandError, match="reason") as blank:
        publish(plant, system.admin.username, reason="   ")
    assert blank.value.returncode == 2
    with pytest.raises(CommandError, match="already") as unchanged:
        publish(plant, system.admin.username, "solcast")
    assert unchanged.value.returncode == 1


def test_rollback_to_solcast_preserves_the_days_before_today(
    monkeypatch: pytest.MonkeyPatch,
    publishing_plant: tuple[System, Plant],
) -> None:
    from pyracast.plants.models import PublishedSeries
    from pyracast.plants.published_series import published_series

    system, plant = publishing_plant
    late = datetime(2026, 11, 28, 22, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: late)
    today = date(2026, 11, 29)
    yesterday = today - timedelta(days=1)
    PublishedSeries.objects.create(
        plant=plant,
        series=VERSION,
        first_day=yesterday,
        recorded_at=SLOT,
        actor=system.admin,
        reason="Start publishing the method",
    )
    result = publish(plant, system.admin.username, "solcast", "--now")
    assert result["previous_series"] == VERSION
    assert result["first_day"] == today.isoformat()
    assert list(
        PublishedSeries.objects.filter(plant=plant).order_by("pk").values_list("series", flat=True)
    ) == [VERSION, "solcast"]
    assert published_series(plant.pk, yesterday) == VERSION
    assert published_series(plant.pk, today) == "solcast"


def test_immediate_rollback_cancels_a_method_publication_after_reminder_preparation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import PublishedSeries
    from pyracast.plants.published_series import published_series

    system, plant, delivery = report_delivery(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    today = SLOT.date()
    tomorrow = today + timedelta(days=1)
    PublishedSeries.objects.create(
        plant=plant,
        series=VERSION,
        first_day=tomorrow,
        recorded_at=SLOT - timedelta(hours=1),
        actor=system.admin,
        reason="Start publishing the method tomorrow",
    )
    assert prepare_delivery(delivery, SLOT)
    delivery.refresh_from_db()
    assert delivery.prepared_at == SLOT
    prepared = delivery.prepared_message
    assert prepared is not None
    assert prepared["report_context"]["days"][1]["date"] == tomorrow.isoformat()
    assert published_series(plant.pk, tomorrow) == VERSION

    result = publish(plant, system.admin.username, "solcast", "--now")

    row_id = result["id"]
    assert isinstance(row_id, int)
    row = PublishedSeries.objects.get(pk=row_id)
    assert row.first_day == today
    assert result["previous_series"] == "solcast"
    assert published_series(plant.pk, tomorrow) == "solcast"


def test_method_publication_cancels_a_scheduled_rollback(
    monkeypatch: pytest.MonkeyPatch, publishing_plant: tuple[System, Plant]
) -> None:
    from pyracast.plants.models import PublishedSeries
    from pyracast.plants.published_series import published_series

    system, plant = publishing_plant
    facts = enroll(system, plant, monkeypatch)
    pending_slot(plant, SLOT)
    pair(plant, facts, SLOT)
    today = SLOT.date()
    tomorrow, rollback = (today + timedelta(days=offset) for offset in (1, 2))
    PublishedSeries.objects.create(
        plant=plant,
        series=VERSION,
        first_day=today,
        recorded_at=SLOT - timedelta(hours=2),
        actor=system.admin,
        reason="Start publishing the method",
    )
    PublishedSeries.objects.create(
        plant=plant,
        series="solcast",
        first_day=rollback,
        recorded_at=SLOT - timedelta(hours=1),
        actor=system.admin,
        reason="Schedule a rollback",
    )
    assert published_series(plant.pk, rollback) == "solcast"

    result = publish(plant, system.admin.username)

    assert result["first_day"] == tomorrow.isoformat()
    assert result["previous_series"] == VERSION
    assert published_series(plant.pk, rollback) == VERSION


def test_immediate_rollback_refuses_when_solcast_is_already_in_force(
    publishing_plant: tuple[System, Plant],
) -> None:
    from pyracast.plants.models import PublishedSeries

    system, plant = publishing_plant
    with pytest.raises(CommandError, match="from the first day onward") as refused:
        publish(plant, system.admin.username, "solcast", "--now")
    assert refused.value.returncode == 1
    assert not PublishedSeries.objects.filter(plant=plant).exists()


def test_publication_refuses_when_the_method_is_already_in_force(
    publishing_plant: tuple[System, Plant],
) -> None:
    from pyracast.plants.models import PublishedSeries

    system, plant = publishing_plant
    row = PublishedSeries.objects.create(
        plant=plant,
        series=VERSION,
        first_day=SLOT.date() + timedelta(days=1),
        recorded_at=SLOT - timedelta(hours=1),
        actor=system.admin,
        reason="Start publishing the method tomorrow",
    )
    with pytest.raises(CommandError, match="from the first day onward") as refused:
        publish(plant, system.admin.username)
    assert refused.value.returncode == 1
    assert list(PublishedSeries.objects.filter(plant=plant)) == [row]


def test_a_busy_plant_refuses_to_publish(
    publishing_plant: tuple[System, Plant],
) -> None:
    system, plant = publishing_plant
    locked, release = Event(), Event()

    def hold() -> None:
        try:
            with transaction.atomic():
                Plant.objects.select_for_update().get(pk=plant.pk)
                locked.set()
                assert release.wait(10)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        work = pool.submit(hold)
        try:
            assert locked.wait(10)
            with pytest.raises(CommandError, match="busy") as busy:
                publish(plant, system.admin.username)
            assert busy.value.returncode == 2
        finally:
            release.set()
        work.result(timeout=10)


def test_publication_refuses_a_plant_trashed_after_lookup(
    publishing_plant: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts.management.commands import publish_forecast_series
    from pyracast.trash import trash_region

    system, plant = publishing_plant

    def lookup(plant_id: int) -> Plant:
        assert plant_id == plant.pk
        trash_region(system.member, system.tenant.pk, system.region.pk)
        return plant

    monkeypatch.setattr(publish_forecast_series, "active_plant", lookup)
    with pytest.raises(CommandError, match="no longer active") as refused:
        publish(plant, system.admin.username)
    assert refused.value.returncode == 2


def test_publication_surfaces_database_failures_other_than_contention(
    publishing_plant: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant = publishing_plant

    def unavailable(*, nowait: bool) -> None:
        assert nowait
        raise OperationalError("Connection lost")

    monkeypatch.setattr(Plant.objects, "select_for_update", unavailable)
    with pytest.raises(OperationalError, match="Connection lost"):
        publish(plant, system.admin.username)
