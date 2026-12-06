from collections.abc import Callable
from unittest.mock import MagicMock

import pytest
from dramatiq.brokers.stub import StubBroker

from pyracast.background.deadlines import ACTORS
from pyracast.background.failures import ItemsFailedError, PhaseOutcome
from pyracast.forecasts.models import DispatcherPhase
from pyracast.orchestration import dispatcher, kinds
from pyracast.orchestration.kinds import KINDS, QUEUES, WORKER_QUEUES, register_actors
from tests.support.domain import NOW


@pytest.mark.parametrize("name", ["look_up_eic", "refresh_settlement_directory"])
def test_directory_checks_run_on_the_meter_queue_with_a_bounded_lease(name: str) -> None:
    actors = register_actors(StubBroker())

    assert name in actors
    assert actors[name].queue_name == "epias"
    assert actors[name].options["max_retries"] == 0
    limit = ACTORS[name].time_limit
    assert limit is not None
    assert actors[name].options["time_limit"] == limit.total_seconds() * 1000
    assert ACTORS[name].longest_run <= ACTORS[name].lease


def test_each_job_kind_has_one_actor_on_its_queue_that_dramatiq_never_retries() -> None:
    actors = register_actors(StubBroker())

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


def test_the_dispatcher_publishes_every_job_kind_in_exactly_one_stored_phase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: dict[str, list[object]] = {}

    def publisher(name: str, result: object) -> Callable[..., object]:
        def publish(*actors: object, **_kwargs: object) -> object:
            received[name] = list(actors)
            return result

        return publish

    for name, result in (
        ("dispatch_notifications", 0),
        ("dispatch_collections", PhaseOutcome(published=0)),
        ("dispatch_revalidations", 0),
        ("dispatch_method_issues", PhaseOutcome(published=0)),
        ("dispatch_retrospective", 0),
        ("dispatch_outage_detection", 0),
        ("dispatch_outage_shadow", 0),
        ("dispatch_calibrations", 0),
        ("dispatch_epias", 0),
    ):
        monkeypatch.setattr(dispatcher, name, publisher(name, result))
    for step in ("purge_expired", "warn_before_purge"):
        monkeypatch.setattr(dispatcher, step, MagicMock())
    monkeypatch.setattr(dispatcher, "RETENTION", ())
    actors = {kind.actor: kind.make_actor(StubBroker()) for kind in KINDS}

    phases = dispatcher.phases(actors, NOW)
    for _name, operation in phases:
        operation()

    assert [name for name, _operation in phases] == [
        "method",
        "notifications",
        "collection",
        "calibration",
        "retention",
        "metering",
        "retrospective",
        "outage_detection",
    ]
    assert {name for name, _operation in phases} == set(DispatcherPhase.values)
    assert list(received)[-4:] == [
        "dispatch_epias",
        "dispatch_retrospective",
        "dispatch_outage_detection",
        "dispatch_outage_shadow",
    ]
    [market_actors] = received["dispatch_epias"]
    assert isinstance(market_actors, dict)
    received["dispatch_epias"] = list(market_actors.values())
    published = [actor for given in received.values() for actor in given]
    assert sorted(map(id, published)) == sorted(map(id, actors.values()))


def test_kgup_dispatch_failure_preserves_production_publications(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actors = register_actors(StubBroker())
    for name in ("reconcile_production", "enqueue_due_epias_jobs", "expire_meter_jobs"):
        monkeypatch.setattr(dispatcher, name, MagicMock())
    monkeypatch.setattr(
        dispatcher, "enqueue_official_schedule_jobs", MagicMock(side_effect=ItemsFailedError(2))
    )
    discovery = MagicMock()
    monkeypatch.setattr(dispatcher, "enqueue_discovery", discovery)
    monkeypatch.setattr(dispatcher, "reserve", lambda now: (kinds.METERING.actor, 42))
    monkeypatch.setattr(dispatcher, "close_old_connections", MagicMock())
    metering = dict(dispatcher.phases(actors, NOW))["metering"]
    with pytest.raises(ItemsFailedError) as failed:
        metering()
    assert (failed.value.count, failed.value.published) == (2, 1)
    discovery.assert_called_once_with(NOW)
