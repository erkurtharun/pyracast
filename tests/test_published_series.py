import ast
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from importlib.util import find_spec
from pathlib import Path

import pytest
from django.db import DatabaseError, IntegrityError, connection, connections, transaction
from pytest_django.fixtures import DjangoAssertNumQueries

from pyracast.db import read_snapshot
from pyracast.method_forecasts.issue import VERSIONS
from pyracast.plants.models import ForecastSeries, Plant
from tests.support.method_issues import VERSION, neutral_plant
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

TODAY = date(2026, 12, 12)
RECORDED = datetime(2026, 12, 11, 20, tzinfo=UTC)
SOLCAST = ForecastSeries.SOLCAST
METHOD = ForecastSeries.OPEN_BLEND_V2


def test_method_series_names_match_the_registered_versions() -> None:
    expected = {VERSION} if find_spec("pyracast.forecast_method.method") is None else set(VERSIONS)
    assert set(ForecastSeries.values) - {SOLCAST} == expected


def test_publication_history_picks_the_latest_applicable_row_per_plant_and_day(
    monkeypatch: pytest.MonkeyPatch, django_assert_num_queries: DjangoAssertNumQueries
) -> None:
    from pyracast.plants.issued_forecasts import published_series_by_day
    from pyracast.plants.models import PublishedSeries
    from pyracast.plants.published_series import published_series

    system, plant = neutral_plant(monkeypatch)
    other = sibling_plant(system)
    before = TODAY - timedelta(days=1)
    later = TODAY + timedelta(days=3)
    with django_assert_num_queries(1):
        assert published_series(plant.pk, TODAY) is SOLCAST

    def record(target: Plant, series: ForecastSeries, day: date, at: datetime) -> None:
        PublishedSeries.objects.create(
            plant=target,
            series=series,
            first_day=day,
            recorded_at=at,
            actor=system.admin,
            reason="Record the output series",
        )

    record(plant, METHOD, TODAY, RECORDED)
    record(plant, SOLCAST, later, RECORDED)
    record(other, METHOD, before, RECORDED)
    assert published_series(plant.pk, before) is SOLCAST
    assert published_series(plant.pk, TODAY) is METHOD
    assert published_series(plant.pk, later) is SOLCAST

    rollback = TODAY + timedelta(days=1)
    record(plant, SOLCAST, rollback, RECORDED + timedelta(hours=1))
    record(plant, METHOD, rollback, RECORDED - timedelta(hours=1))
    record(plant, METHOD, later + timedelta(days=1), RECORDED + timedelta(hours=2))
    with django_assert_num_queries(1):
        days = published_series_by_day(plant.pk, before, later)
    assert days == {
        before: SOLCAST,
        TODAY: METHOD,
        rollback: SOLCAST,
        rollback + timedelta(days=1): SOLCAST,
        later: SOLCAST,
    }
    assert days == {day: published_series(plant.pk, day) for day in days}
    with django_assert_num_queries(1):
        clamped = published_series_by_day(plant.pk, rollback, later)
    assert clamped == {
        day: published_series(plant.pk, day)
        for day in (
            rollback + timedelta(days=offset) for offset in range((later - rollback).days + 1)
        )
    }
    with django_assert_num_queries(0):
        assert published_series_by_day(plant.pk, later, before) == {}


def test_publication_is_immutable_and_requires_a_known_series(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import PublishedSeries

    system, plant = neutral_plant(monkeypatch)
    row = PublishedSeries.objects.create(
        plant=plant,
        series=METHOD,
        first_day=TODAY,
        recorded_at=RECORDED,
        actor=system.admin,
        reason="Start publishing the method",
    )
    with pytest.raises(DatabaseError, match="immutable"), transaction.atomic():
        PublishedSeries.objects.filter(pk=row.pk).update(series=SOLCAST)
    with (
        pytest.raises(DatabaseError, match="immutable"),
        transaction.atomic(),
        connection.cursor() as cursor,
    ):
        cursor.execute("UPDATE plants_publishedseries SET reason = %s", ["Change the reason"])
    with pytest.raises(IntegrityError, match="publishedseries_series_chk"), transaction.atomic():
        PublishedSeries.objects.create(
            plant=plant,
            series="unknown",
            first_day=TODAY,
            recorded_at=RECORDED,
            actor=system.admin,
            reason="Unregistered series",
        )
    row.refresh_from_db()
    assert row.series == VERSION


def test_publication_inserted_during_a_snapshot_is_visible_on_the_next_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import PublishedSeries
    from pyracast.plants.published_series import published_series

    system, plant = neutral_plant(monkeypatch)

    def record() -> None:
        try:
            PublishedSeries.objects.create(
                plant_id=plant.pk,
                series=METHOD,
                first_day=TODAY,
                recorded_at=RECORDED,
                actor_id=system.admin.pk,
                reason="Start publishing the method",
            )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool, read_snapshot():
        assert published_series(plant.pk, TODAY) is SOLCAST
        pool.submit(record).result(timeout=10)
        assert published_series(plant.pk, TODAY) is SOLCAST
    assert published_series(plant.pk, TODAY) is METHOD


def test_application_code_never_writes_publication_rows() -> None:
    package = Path(__file__).resolve().parents[1] / "src" / "pyracast"
    writers = []
    for source in package.rglob("*.py"):
        relative = source.relative_to(package)
        if "migrations" in relative.parts:
            continue
        for node in ast.walk(ast.parse(source.read_bytes(), filename=str(relative))):
            if isinstance(node, ast.Call) and (
                ast.unparse(node.func) == "PublishedSeries"
                or ast.unparse(node.func)
                in {
                    f"PublishedSeries.objects.{method}"
                    for method in ("create", "bulk_create", "get_or_create", "update_or_create")
                }
            ):
                writers.append(relative.as_posix())
    assert writers == []
