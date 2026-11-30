import json
from datetime import timedelta
from io import StringIO

import pytest
from django.conf import LazySettings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from tests.support.method_issues import (
    HISTORY_FROM,
    SLOT,
    enroll,
    fake_version,
    neutral_plant,
    pending_slot,
    recorded_access,
    weather_transport,
)

pytestmark = pytest.mark.django_db(transaction=True)

CAPACITY = ("2025-11-01:92:70", "2026-11-30:100:76")


@pytest.mark.parametrize(
    "values",
    [
        ("2026-11-30:100:76", "2025-11-01:92:70"),
        ("2025-11-01:0:70",),
        ("2025-11-01:92:-1",),
        ("2025-11-01:nan:70",),
        ("2025-11-01:92:inf",),
        ("2025-11-02:92:70",),
    ],
)
def test_enrolment_requires_ordered_positive_capacity_from_the_history_start(
    monkeypatch: pytest.MonkeyPatch, values: tuple[str, ...]
) -> None:
    from pyracast.plants.models import PlantMethodFacts

    system, plant = neutral_plant(monkeypatch)
    with pytest.raises(CommandError) as error:
        call_command(
            "set_method_facts",
            "--username",
            system.admin.username,
            "--plant-id",
            str(plant.pk),
            "--altitude-m",
            "1000",
            "--history-from",
            HISTORY_FROM.isoformat(),
            "--reason",
            "Dated capacities",
            *[part for value in values for part in ("--facts", value)],
        )
    assert error.value.returncode == 2
    assert not PlantMethodFacts.objects.filter(plant=plant).exists()


def test_only_platform_administrators_can_enrol_a_plant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import PlantMethodFacts

    system, plant = neutral_plant(monkeypatch)
    output = StringIO()
    args = (
        "--plant-id",
        str(plant.pk),
        "--altitude-m",
        "1000",
        "--history-from",
        HISTORY_FROM.isoformat(),
        "--reason",
        "Dated capacities",
        "--facts",
        CAPACITY[0],
        "--facts",
        CAPACITY[1],
    )
    with pytest.raises(CommandError) as error:
        call_command("set_method_facts", "--username", system.member.username, *args, stdout=output)
    assert error.value.returncode == 2
    assert not PlantMethodFacts.objects.filter(plant=plant).exists()

    call_command("set_method_facts", "--username", system.admin.username, *args, stdout=output)
    stored = PlantMethodFacts.objects.get(plant=plant)
    assert stored.altitude_m == 1000
    assert stored.revision == 1
    assert stored.actor_id == system.admin.pk
    assert str(stored.pk) in output.getvalue()


def test_status_replays_the_same_inputs_after_another_run_is_stored(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.runtime import deliver_method_issue

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    weather_transport(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)
    deliver_method_issue(job.pk)

    flags = ("--username", system.admin.username, "--plant-id", str(plant.pk))
    output = StringIO()
    call_command("forecast_method_status", *flags, stdout=output)
    report = json.loads(output.getvalue())
    assert report["facts_revision"] == 1
    assert report["slots"][0]["attempts"] == 1
    assert {row["status"] for row in report["slots"][0]["issues"]} == {"issued"}

    later = SLOT + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: later)
    deliver_method_issue(pending_slot(plant, later).pk)
    output = StringIO()
    call_command(
        "forecast_method_status", *flags, "--export-inputs", SLOT.isoformat(), stdout=output
    )
    replay = json.loads(output.getvalue())
    assert replay["digests_equal"] is True
    assert replay["inputs"]["slot_at"] == SLOT.isoformat()
