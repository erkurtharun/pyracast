import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from tests.support.forecast_history import add_history
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)
PAYLOAD_CEILING_BYTES = 64_000


def _costs(read: SeriesReads) -> dict[int, tuple[int, int]]:
    costs = {}
    for offset in (-3, -1, 0, 1, 2):
        with CaptureQueriesContext(connection) as queries:
            response = read.client.get(
                read.path("forecast"), {"date": local_day(offset).isoformat()}
            )
        assert response.status_code == 200
        costs[offset] = (len(queries), len(response.content))
    return costs


def test_forecast_reads_cost_the_same_at_ten_times_the_history(series_reads: SeriesReads) -> None:
    read = series_reads
    read.publish(-1)
    for offset in (-1, 0, 1):
        read.issue(offset)
    add_history(read.system, read.plant, range(1))
    read.forecast(0)
    small = _costs(read)
    add_history(read.system, read.plant, range(1, 10))
    large = _costs(read)
    assert large == small
    assert max(size for _, size in large.values()) <= PAYLOAD_CEILING_BYTES
