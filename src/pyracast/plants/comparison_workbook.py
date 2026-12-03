from collections.abc import Iterable, Iterator, Sequence
from datetime import date, datetime
from io import BytesIO
from typing import TypedDict, cast
from zoneinfo import ZoneInfo

from django.utils.text import slugify
from django.utils.translation import gettext as _
from openpyxl import Workbook
from openpyxl.cell.cell import Cell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo
from openpyxl.worksheet.worksheet import Worksheet

from pyracast.plants.compared_hours import ComparedHour

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

_DATE = "yyyy-mm-dd"
_MOMENT = "yyyy-mm-dd hh:mm"
_ENERGY = "#,##0.000"
_HEADER_FONT = Font(bold=True, color="FFFFFF")
_HEADER_FILL = PatternFill("solid", fgColor="09383A")
_WRAP = Alignment(wrap_text=True, vertical="center")

type MomentCell = tuple[datetime | str, str]
type Value = date | float | MomentCell | None
type Column = tuple[str, int, str]


class ComparisonDay(TypedDict):
    date: date
    forecast_slot_at: datetime | None
    measured_energy_mwh: float | None
    predicted_energy_mwh: float | None
    error_mwh: float | None
    hours: Sequence[ComparedHour]


class ComparisonWorkbookData(TypedDict):
    plant_name: str
    timezone: str
    start_date: date
    end_date: date
    days: Sequence[ComparisonDay]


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
            cell_value: date | float | str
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
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
