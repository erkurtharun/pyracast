from datetime import datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from zoneinfo import ZoneInfo

import pytest
from openpyxl import load_workbook

from pyracast.plants.compared_hours import rounded_mwh
from pyracast.plants.models import MeasurementBasis, ProductionObservation
from tests.support.series_reads import (
    SeriesReads,
    company_plan,
    local_day,
    official_day,
    official_mapping,
    plan_day_start,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)

DECEMBER_HOURS = (
    ("0", "0.05", "0.27"),
    ("0", "2.03", "10.30"),
    ("6.28", "4.07", "20.30"),
    ("13.90", "9.60", "29.00"),
    ("31.18", "13.08", "23.60"),
    ("38.42", "13.87", "25.30"),
    ("37.18", "11.76", "20.00"),
    ("27.89", "7.34", "21.30"),
    ("11.01", "3.00", "19.10"),
    ("2.89", "1.62", "10.30"),
    ("0", "0.06", "0.22"),
)


def _morning(offset: int) -> datetime:
    return datetime.combine(local_day(offset - 1), time(9, 50), ZoneInfo("Europe/Istanbul"))


def test_comparison_scores_paired_hours_and_whole_day_totals(series_reads: SeriesReads) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    read.meter(-1, 0, by_hour={hour: float(a) for hour, (a, _, _) in enumerate(DECEMBER_HOURS, 7)})
    read.issue(
        -1,
        issued_at=_morning(-1),
        power_mw=0,
        by_hour={hour: float(f) for hour, (_, f, _) in enumerate(DECEMBER_HOURS, 7)},
    )
    official_day(
        read,
        mapping,
        -1,
        energy={hour: Decimal(p) for hour, (_, _, p) in enumerate(DECEMBER_HOURS, 7)},
    )

    answer = read.read("performance", plan_mode="automatic")
    [day] = answer["days"]
    assert (day["measured_energy_mwh"], day["predicted_energy_mwh"], day["error_mwh"]) == (
        168.75,
        66.48,
        -102.27,
    )
    plan = day["plan_comparison"]
    assert (plan["planned_energy_mwh"], plan["plan_error_mwh"]) == (179.69, 10.94)
    assert (plan["forecast_hourly_mae_mwh"], plan["plan_hourly_mae_mwh"]) == (9.69, 9.08)
    assert (day["hourly_mae_mwh"], day["matched_hours"], plan["matched_hours"]) == (9.69, 11, 11)
    summary = answer["plan_comparison"]
    assert (
        summary["forecast_closer_days"],
        summary["plan_closer_days"],
        summary["equal_days"],
    ) == (0, 1, 0)
    assert (summary["compared_hour_days"], summary["compared_plan_days"]) == (1, 1)
    assert (summary["forecast_daily_mae_mwh"], summary["plan_daily_mae_mwh"]) == (102.27, 10.94)
    outcomes = [
        (
            abs(
                Decimal(str(hour["forecast_energy_mwh"])) - Decimal(str(hour["actual_energy_mwh"]))
            ),
            abs(Decimal(str(hour["planned_energy_mwh"])) - Decimal(str(hour["actual_energy_mwh"]))),
        )
        for hour in plan["hours"]
    ]
    assert sum(forecast < plan for forecast, plan in outcomes) == 7
    assert sum(plan < forecast for forecast, plan in outcomes) == 4
    for language in ("en", "tr"):
        response = read.client.get(
            read.path("performance/export"),
            {"plan_mode": "automatic"},
            headers={"Accept-Language": language},
        )
        assert response.status_code == 200
        daily, hourly = load_workbook(BytesIO(response.content)).worksheets
        assert [daily.cell(2, col).value for col in range(2, 11)] == [
            168.75,
            66.48,
            179.69,
            -102.27,
            10.94,
            9.69,
            9.08,
            11,
            None,
        ]
        assert daily["F2"].number_format == "#,##0.00"
        assert hourly["C2"].value == 0


def test_rounding_uses_half_away_from_zero_and_preserves_large_values() -> None:
    assert rounded_mwh(2.675) == 2.68
    assert rounded_mwh(0.605) == 0.61
    assert rounded_mwh(-2.675) == -2.68
    assert rounded_mwh(1e308) == 1e308
    assert rounded_mwh(None) is None


def test_comparison_rounds_inputs_before_deriving_hourly_errors(series_reads: SeriesReads) -> None:
    read = series_reads
    read.meter(-1, 0.605)
    read.issue(-1, issued_at=_morning(-1), power_mw=2.675)
    [day] = read.compare(-1, -1)
    hour = day["hours"][4]
    assert (hour["measured_energy_mwh"], hour["predicted_energy_mwh"], hour["error_mwh"]) == (
        0.61,
        2.68,
        2.07,
    )


def test_rounding_plan_figures_preserves_raw_precision_in_costs(series_reads: SeriesReads) -> None:
    company_plan(series_reads, -1, {12: 1}, priced=True)
    series_reads.issue(-1, issued_at=_morning(-1), power_mw=0)
    series_reads.meter(-1, 0, by_hour={12: 0.605})
    [day] = series_reads.read("performance", plan_source="company")["days"]
    [hour] = day["plan_comparison"]["hours"]
    assert hour["actual_energy_mwh"] == 0.61
    assert Decimal(hour["plan_cost"]) == Decimal("3.95")
    assert Decimal(hour["pyracast_cost"]) == Decimal("2.42")


def test_plan_counts_rounded_ties_and_omits_incomplete_days(series_reads: SeriesReads) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset, forecast, plan in ((-4, 1, 2), (-3, 2, 1), (-2, 1, 1), (-1, 1, 2)):
        read.meter(offset, 0)
        read.issue(
            offset,
            issued_at=_morning(offset),
            power_mw=forecast,
            by_hour={12: 1.04} if offset == -2 else None,
        )
        schedule = dict.fromkeys(range(24), Decimal(plan))
        if offset == -2:
            schedule[12] = Decimal("0.96")
        official_day(read, mapping, offset, energy=schedule)
    start = plan_day_start(read, -1)
    ProductionObservation.objects.filter(
        plant=read.plant, starts_at=start + timedelta(hours=12)
    ).delete()

    answer = read.read(
        "performance",
        start_date=local_day(-4).isoformat(),
        end_date=local_day(-1).isoformat(),
        plan_mode="automatic",
    )
    summary = answer["plan_comparison"]
    assert (
        summary["forecast_closer_days"],
        summary["plan_closer_days"],
        summary["equal_days"],
    ) == (1, 1, 1)
    assert (summary["compared_hour_days"], summary["compared_plan_days"]) == (4, 3)


@pytest.mark.parametrize(
    ("first", "last", "expected"),
    [
        (
            -4,
            -1,
            (None, "incomplete_or_invalid_day", None, "production_not_in_yet"),
        ),
        (-3, -3, ("incomplete_or_invalid_day",)),
        (-1, -1, ("production_not_in_yet",)),
        (-12, -9, ("incomplete_or_invalid_day",) * 4),
    ],
)
def test_recent_missing_production_waits_only_after_the_last_complete_day(
    series_reads: SeriesReads, first: int, last: int, expected: tuple[str | None, ...]
) -> None:
    read = series_reads
    for offset in (-4, -2):
        read.meter(offset)
    for offset in range(-4, 0):
        read.issue(offset)

    days = read.compare(first, last)
    assert tuple(day["reason"] for day in days) == expected


def test_latest_comparison_without_production_falls_back_to_yesterday(
    series_reads: SeriesReads,
) -> None:
    [day] = series_reads.read("performance")["days"]
    assert day["date"] == local_day(-1).isoformat()
    assert day["reason"] == "production_not_in_yet"
