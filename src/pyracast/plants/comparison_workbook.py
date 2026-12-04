from collections.abc import Iterable, Iterator, Sequence
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from typing import NotRequired, TypedDict, cast
from zoneinfo import ZoneInfo

from django.utils.text import slugify
from django.utils.translation import gettext as _
from openpyxl import Workbook
from openpyxl.cell.cell import Cell
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo
from openpyxl.worksheet.worksheet import Worksheet

from pyracast.epias import TIMEZONE
from pyracast.plants.compared_hours import ComparedHour
from pyracast.plants.plan_comparison import PlanComparisonDay, PlanMode

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

_DATE = "yyyy-mm-dd"
_MOMENT = "yyyy-mm-dd hh:mm"
_ENERGY = "#,##0.000"
_HEADER_FONT = Font(bold=True, color="FFFFFF")
_HEADER_FILL = PatternFill("solid", fgColor="09383A")
_WRAP = Alignment(wrap_text=True, vertical="center")

type MomentCell = tuple[datetime | str, str]
type Value = date | float | Decimal | str | MomentCell | None
type Column = tuple[str, int, str]


class ComparisonDay(TypedDict):
    date: date
    forecast_slot_at: datetime | None
    measured_energy_mwh: float | None
    predicted_energy_mwh: float | None
    error_mwh: float | None
    hours: Sequence[ComparedHour]
    plan_comparison: NotRequired[PlanComparisonDay | None]


class WorkbookPlanMode(TypedDict):
    mode: PlanMode


class ComparisonWorkbookData(TypedDict):
    plant_name: str
    timezone: str
    start_date: date
    end_date: date
    days: Sequence[ComparisonDay]
    plan_comparison: NotRequired[WorkbookPlanMode]


def comparison_filename(data: ComparisonWorkbookData) -> str:
    plant = slugify(data["plant_name"].replace("\u0131", "i"))[:60].rstrip("-_") or "plant"
    kind = _("comparison")
    return f"pyracast-{plant}-{data['start_date']}-{data['end_date']}-{kind}.xlsx"


def _moment_cell(local: datetime, *, show_offset: bool = False) -> MomentCell:
    show_offset = show_offset or local.utcoffset() != local.replace(fold=1 - local.fold).utcoffset()
    wall_time = local.replace(tzinfo=None)
    if local.year < 1900:
        return (local if show_offset else wall_time).isoformat(), ""
    if show_offset:
        offset = local.isoformat()[len(wall_time.isoformat()) :]
        return wall_time, f'{_MOMENT}" (UTC{offset})"'
    return wall_time, _MOMENT


def _forecast_time(day: ComparisonDay, zone: ZoneInfo) -> MomentCell | None:
    slot = day["forecast_slot_at"]
    return _moment_cell(slot.astimezone(zone)) if slot is not None else None


def _daily_rows(data: ComparisonWorkbookData, zone: ZoneInfo) -> Iterator[tuple[Value, ...]]:
    for day in data["days"]:
        yield (
            day["date"],
            day["measured_energy_mwh"],
            day["predicted_energy_mwh"],
            day["error_mwh"],
            _forecast_time(day, zone),
        )


def _hourly_rows(data: ComparisonWorkbookData, zone: ZoneInfo) -> Iterator[tuple[Value, ...]]:
    for day in data["days"]:
        slot = _forecast_time(day, zone)
        for hour in day["hours"]:
            start = hour.start.astimezone(zone)
            end = hour.end.astimezone(zone)
            crosses_transition = start.utcoffset() != end.utcoffset()
            yield (
                _moment_cell(start, show_offset=crosses_transition),
                _moment_cell(end, show_offset=crosses_transition),
                hour.measured_energy_mwh,
                hour.predicted_energy_mwh,
                hour.error_mwh,
                slot,
            )


def _sheet(
    sheet: Worksheet, table_name: str, columns: Sequence[Column], rows: Iterable[tuple[Value, ...]]
) -> None:
    sheet.freeze_panes = "A2"
    for index, (title, width, _format) in enumerate(columns, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
        header = sheet.cell(1, index, title)
        header.font = _HEADER_FONT
        header.fill = _HEADER_FILL
        header.alignment = _WRAP
    sheet.row_dimensions[1].height = 29
    for row_index, row in enumerate(rows, 2):
        for index, ((_title, _width, number_format), value) in enumerate(
            zip(columns, row, strict=True), 1
        ):
            if value is None:
                continue
            cell = cast(Cell, sheet.cell(row_index, index))
            cell_value: date | float | Decimal | str
            if isinstance(value, tuple):
                cell_value, number_format = value
            elif isinstance(value, date) and value.year < 1900:
                cell_value = value.isoformat()
            else:
                cell_value = value
            cell.value = cell_value
            if isinstance(cell_value, str):
                cell.data_type = "s"
                cell.alignment = _WRAP
            else:
                cell.number_format = number_format
    if sheet.max_row > 1:
        end_column = get_column_letter(len(columns))
        table = Table(displayName=table_name, ref=f"A1:{end_column}{sheet.max_row}")
        table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
        sheet.add_table(table)


def _plan_rows(
    plans: Sequence[PlanComparisonDay], zone: ZoneInfo, *, official: bool, priced: bool
) -> Iterator[tuple[Value, ...]]:
    for plan in plans:
        cutoff = _moment_cell(plan["comparison_cutoff_at"].astimezone(zone))
        slot = (
            plan["forecast_issued_at"] or plan["forecast_slot_at"]
            if official
            else plan["forecast_slot_at"]
        )
        reference = _moment_cell(slot.astimezone(zone)) if slot is not None else None
        retrieved = plan["retrieved_at"]
        for hour in plan["hours"]:
            start, end = hour["start"].astimezone(zone), hour["end"].astimezone(zone)
            actual, forecast = hour["actual_energy_mwh"], hour["forecast_energy_mwh"]
            planned = hour["planned_energy_mwh"]
            difference = (
                abs(planned - actual) - abs(forecast - actual)
                if plan["measurement_basis_matches"] and actual is not None and forecast is not None
                else None
            )
            row = (
                _moment_cell(start, show_offset=start.utcoffset() != end.utcoffset()),
                planned,
                actual,
                forecast,
                difference,
                cutoff,
                reference,
            )
            if official:
                yield (*row, _moment_cell(retrieved.astimezone(zone)) if retrieved else None)
            elif priced:
                yield (*row, hour["savings"], hour["currency"])
            else:
                yield row


def _plan_sheet(workbook: Workbook, data: ComparisonWorkbookData, zone: ZoneInfo) -> None:
    plans = [plan for day in data["days"] if (plan := day.get("plan_comparison")) is not None]
    if not plans:
        return
    summary = data.get("plan_comparison")
    historical = summary is not None and summary["mode"] == "historical"
    official = plans[0]["source"] == "epias_first_kgup"
    if official:
        zone = TIMEZONE
    priced = not official and any(
        hour["savings"] is not None for plan in plans for hour in plan["hours"]
    )
    if official:
        title = _("First KGÜP simulation") if historical else _("First KGÜP")
    else:
        title = _("Plan simulation") if historical else _("Submitted plan")
    sheet = workbook.create_sheet(title)
    columns = [
        (_("Hour starting"), 34, ""),
        (_("First KGÜP (MWh)") if official else _("Plant plan (MWh)"), 22, _ENERGY),
        (_("Actual (MWh)"), 20, _ENERGY),
        (
            _("Simulated forecast (MWh)") if historical else _("Pyracast forecast (MWh)"),
            28,
            _ENERGY,
        ),
        (_("Reduction in deviation (MWh)"), 29, _ENERGY),
        (_("Comparison cutoff") if official else _("Plan submission time"), 34, ""),
        (
            _("Forecast publication time")
            if official and not historical
            else _("Forecast reference time"),
            34,
            "",
        ),
    ]
    if official:
        columns.append((_("EPİAŞ retrieval time"), 34, ""))
    if priced:
        columns.extend([(_("Estimated cost reduction"), 28, "#,##0.00"), (_("Currency"), 14, "")])
    _sheet(
        sheet,
        "PlantPlanComparison",
        columns,
        _plan_rows(plans, zone, official=official, priced=priced),
    )
    if official and any(not plan["measurement_basis_matches"] for plan in plans):
        sheet["E1"].comment = Comment(
            _("Deviation requires a verified common metering basis and all three hourly values."),
            "Pyracast",
        )
    if historical:
        first_row = 2
        for plan in plans:
            calculated = plan["forecast_calculated_at"]
            if plan["hours"] and calculated is not None:
                when = calculated.astimezone(zone).isoformat(sep=" ", timespec="minutes")
                note = _("Simulation calculated on %(moment)s.") % {"moment": when}
                if plan["forecast_configuration_assumed"]:
                    note += " " + _(
                        "Uses plant settings approved after the forecast reference time."
                    )
                sheet.cell(first_row, 7).comment = Comment(note, "Pyracast")
            first_row += len(plan["hours"])


def comparison_workbook(data: ComparisonWorkbookData) -> bytes:
    workbook = Workbook()
    daily = cast(Worksheet, workbook.active)
    daily.title = _("Daily comparison")
    hourly = workbook.create_sheet(_("Hourly comparison"))
    zone = ZoneInfo(data["timezone"])
    actual = (_("Actual (MWh)"), 20, _ENERGY)
    forecast = (_("Forecast (MWh)"), 20, _ENERGY)
    forecast_time = (_("Forecast reference time"), 34, "")
    difference = (_("Forecast \u2212 actual (MWh)"), 29, _ENERGY)
    _sheet(
        daily,
        "DailyComparison",
        ((_("Date"), 15, _DATE), actual, forecast, difference, forecast_time),
        _daily_rows(data, zone),
    )
    _sheet(
        hourly,
        "HourlyComparison",
        (
            (_("Start"), 34, ""),
            (_("End"), 34, ""),
            actual,
            forecast,
            difference,
            forecast_time,
        ),
        _hourly_rows(data, zone),
    )
    _plan_sheet(workbook, data, zone)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
