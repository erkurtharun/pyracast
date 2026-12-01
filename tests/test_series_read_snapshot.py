from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import pytest
from django.db import connection, connections

from tests.support.series_reads import SeriesReads, days_by_date, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("endpoint", ["forecast", "days"])
def test_publication_committed_during_a_read_takes_effect_on_the_next_read(
    series_reads: SeriesReads, endpoint: str
) -> None:
    series_reads.snapshot(1)
    series_reads.issue(1)

    def read_day() -> dict[str, Any]:
        if endpoint == "forecast":
            return series_reads.forecast(1)
        return days_by_date(series_reads)[local_day(1).isoformat()]

    baseline = read_day()
    barrier = Barrier(2, timeout=10)
    opened = False

    def commit_row() -> None:
        try:
            barrier.wait()
            series_reads.publish(1)
            barrier.wait()
        finally:
            connections.close_all()

    def after_plant_read(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: Any
    ) -> Any:
        nonlocal opened
        result = execute(sql, params, many, context)
        if not opened and connection.in_atomic_block and 'FROM "plants_plant"' in sql:
            opened = True
            barrier.wait()
            barrier.wait()
        return result

    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(commit_row)
        with connection.execute_wrapper(after_plant_read):
            during = read_day()
        writer.result(timeout=10)

    assert during == baseline
    assert read_day().get("issue") is not None
