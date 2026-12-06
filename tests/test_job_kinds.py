from collections.abc import Callable, Mapping
from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from dramatiq import Actor
from dramatiq.brokers.stub import StubBroker

from pyracast.background.deadlines import ACTORS, DRAIN, LEASE, STOP_GRACE, TIME_LIMIT, ActorBound
from pyracast.background.failures import ItemsFailedError, PhaseOutcome
from pyracast.forecasts.models import DispatcherPhase
from pyracast.method_forecasts.background_admission import BackgroundKind
from pyracast.orchestration import dispatcher, kinds
from pyracast.orchestration.kinds import KINDS, QUEUES, WORKER_QUEUES, register_actors
from tests.support.domain import NOW


def test_each_job_kind_has_one_actor_on_its_queue_that_dramatiq_never_retries() -> None:
    actors = register_actors(StubBroker())

    assert len(actors) == 13
    assert set(actors) == {kind.actor for kind in KINDS} == set(ACTORS)
    for kind in KINDS:
        assert actors[kind.actor].queue_name == kind.queue
        assert actors[kind.actor].options["max_retries"] == 0
    assert set(QUEUES) == {kind.queue for kind in KINDS}
    assert set(WORKER_QUEUES) == set(QUEUES) - {kinds.MAIL_QUEUE}
    assert (
        kinds.METERING.queue
        == kinds.OFFICIAL_SCHEDULE.queue
        == kinds.OFFICIAL_SCHEDULE_DISCOVERY.queue
        == "epias"
    )
    assert kinds.OUTAGE_DETECTION.queue == kinds.OUTAGE_SHADOW.queue == "outages"


def test_weather_history_uses_the_bounded_retrospective_worker() -> None:
    actors = register_actors(StubBroker())

    assert (timedelta(seconds=600), timedelta(seconds=660)) == (DRAIN, STOP_GRACE)
    assert "load_weather_history" in actors
    actor = actors["load_weather_history"]
    assert actor.queue_name == "retrospective"
    assert actor.options["max_retries"] == 0
    assert actor.options["time_limit"] == 210_000
    assert ACTORS["load_weather_history"] == ActorBound(LEASE, TIME_LIMIT)


def test_the_dispatcher_routes_actors_through_their_stored_phases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: dict[str, list[str]] = {}

    def publisher(name: str, result: object) -> Callable[..., object]:
        def publish(*actors: object, **_kwargs: object) -> object:
            received[name] = [actor.actor_name for actor in actors if isinstance(actor, Actor)]
            return result

        return publish

    def publish_background(actors: Mapping[BackgroundKind, Actor[[int], None]]) -> int:
        assert set(actors) == set(BackgroundKind)
        received["dispatch_background"] = [actors[kind].actor_name for kind in BackgroundKind]
        return 1

    for name, result in (
        ("dispatch_notifications", 0),
        ("dispatch_collections", PhaseOutcome(published=0)),
        ("dispatch_revalidations", 0),
        ("dispatch_method_issues", PhaseOutcome(published=0)),
        ("dispatch_outage_detection", 0),
        ("dispatch_outage_shadow", 0),
        ("dispatch_calibrations", 0),
        ("dispatch_epias", 0),
        ("dispatch_official_schedule", 0),
        ("dispatch_official_schedule_discovery", 0),
    ):
        monkeypatch.setattr(dispatcher, name, publisher(name, result))
    monkeypatch.setattr(dispatcher, "reconcile", publisher("reconcile", PhaseOutcome()))
    monkeypatch.setattr(dispatcher, "dispatch_background", publish_background)
    for step in ("purge_expired", "warn_before_purge"):
        monkeypatch.setattr(dispatcher, step, MagicMock())
    monkeypatch.setattr(dispatcher, "RETENTION", ())
    actors = register_actors(StubBroker())

    phases = dispatcher.phases(actors, NOW)
    assert [name for name, _operation in phases] == [
        "method",
        "notifications",
        "collection",
        "calibration",
        "retention",
        "metering",
        "reconcile",
        "background",
        "outage_detection",
    ]
    assert {name for name, _operation in phases} == set(DispatcherPhase.values)
    outcomes = {name: operation() for name, operation in phases}
    assert outcomes["metering"] == PhaseOutcome(published=0)
    assert outcomes["reconcile"] == PhaseOutcome()
    assert outcomes["background"] == PhaseOutcome(published=1)
    assert received == {
        "dispatch_method_issues": ["issue_method_forecast"],
        "dispatch_notifications": ["send_forecast_reminder", "send_outbound_mail"],
        "dispatch_collections": ["collect_forecast"],
        "dispatch_revalidations": ["revalidate_provider_account"],
        "dispatch_calibrations": ["calibrate_plant"],
        "dispatch_epias": ["collect_epias"],
        "dispatch_official_schedule": ["collect_first_kgup"],
        "dispatch_official_schedule_discovery": ["discover_first_kgup"],
        "reconcile": [],
        "dispatch_background": [
            "load_weather_history",
            "collect_epias",
            "compute_retrospective_unit",
        ],
        "dispatch_outage_detection": ["detect_outages"],
        "dispatch_outage_shadow": ["evaluate_outage_shadow"],
    }


def test_kgup_dispatch_failure_preserves_production_publications(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actors = register_actors(StubBroker())
    production = MagicMock(return_value=4)
    official_error = ItemsFailedError(2)
    official_error.published = 3
    monkeypatch.setattr(dispatcher, "dispatch_epias", production)
    monkeypatch.setattr(
        dispatcher, "dispatch_official_schedule", MagicMock(side_effect=official_error)
    )
    discovery = MagicMock(return_value=5)
    monkeypatch.setattr(dispatcher, "dispatch_official_schedule_discovery", discovery)
    monkeypatch.setattr(dispatcher, "close_old_connections", MagicMock())
    metering = dict(dispatcher.phases(actors, NOW))["metering"]
    assert metering() == PhaseOutcome(published=12, error="items_failed:2")
    production.assert_called_once_with(actors[kinds.METERING.actor])
    discovery.assert_called_once_with(actors[kinds.OFFICIAL_SCHEDULE_DISCOVERY.actor], now=NOW)
