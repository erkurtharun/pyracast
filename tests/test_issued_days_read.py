import pytest

from tests.support.series_reads import SeriesReads, days_by_date, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


def test_saved_day_uses_the_hourly_issue_and_its_issue_time(series_reads: SeriesReads) -> None:
    series_reads.snapshot(1)
    series_reads.issue(1)
    series_reads.publish(1)

    day = days_by_date(series_reads)[local_day(1).isoformat()]
    shown = series_reads.forecast(1)
    assert day.get("issue") is not None
    assert day["issue"] == shown["issue"]
    assert day["collected_at"] == shown["issue"]["issued_at"]
    assert day["total_mwh"] == shown["result"]["daylight"]["energy_mwh"]
    assert [row["mwh"] for row in day["rows"]] == [
        row["energy_mwh"] for row in shown["result"]["intervals"]
    ]


def test_damaged_issue_refuses_only_its_day_and_logs_the_record(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture
) -> None:
    series_reads.snapshot(1)
    issue = series_reads.issue(1, damage=True)
    series_reads.issue(2)
    series_reads.publish(1)

    response = series_reads.client.get(
        series_reads.path("forecast"),
        {"date": local_day(1).isoformat(), "resolution_minutes": "60"},
    )
    assert response.status_code == 400
    assert response.json()["code"] == "calculation_out_of_range"
    assert faults(caplog) == 1
    assert f"record=method_issue:{issue.pk}" in caplog.text
    caplog.clear()

    days = days_by_date(series_reads)
    damaged, healthy = (days[local_day(offset).isoformat()] for offset in (1, 2))
    assert damaged["unavailable_reason"] == "calculation_out_of_range"
    assert damaged["rows"] == []
    assert damaged["issue"] is None
    assert healthy["issue"] is not None
    assert healthy["rows"]
    assert faults(caplog) == 1
    assert f"record=method_issue:{issue.pk}" in caplog.text


def faults(caplog: pytest.LogCaptureFixture) -> int:
    return sum("forecast_read_fault" in record.getMessage() for record in caplog.records)
