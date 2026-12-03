# Compare measured production with forecasts

A workspace member opens Production > Comparison on a plant and chooses a date range of past days. The screen shows daily and hourly accuracy, actual production beside the scored forecast, and reasons for days not compared. Forecast figures include eligible live issues and past-day estimates. The read writes only session bookkeeping and makes no provider call.

## Entry points

- `ForecastPerformance` opens in a plant's Production > Comparison view. It initially requests yesterday in the plant's time zone.
- The date range selector offers Yesterday, Last 7 days, Last 30 days and a custom range. Presets end on the latest completed local day and apply immediately. Custom dates apply together and can span up to one inclusive calendar year. Applying them closes the editor and displays the chosen dates in the selector. Choosing Custom range reopens it. The address stores the applied range and optional forecast time.
- Forecast time offers Automatic and the available reference times when there is a choice. A time change applies to the displayed dates. Switching date ranges resets the time to Automatic.
- The single-day view shows actual generation, forecast generation and their signed difference in MWh. Multi-day ranges show accuracy across matched pairs, a chart of absolute daily errors and a daily table with up to 30 rows per page. For two to seven days, the chart labels each date and its error and sits beside the table when space permits. Missing values display as a dash. A day with forecast data and incomplete measurements keeps its forecast visible.
- Days without a score are grouped by reason. Provisional measurements are identified alongside their dates.
- Download opens a panel with an Excel workbook, a daily CSV and, when hours are available, an hourly CSV. Excel sends the applied range and forecast time to `GET /api/tenants/{t}/regions/{r}/plants/{p}/performance/export/`. It uses the same comparison read and authorizes and throttles the request in the same way. The localized workbook includes a daily sheet with one row per requested day and an hourly sheet with every listed hour, or just its headings when no hours are listed.
- Both sheets start with dates or interval timestamps, actual and forecast energy, and their signed difference. Time cells use the comparison's production time zone, with separate UTC offset columns for each timestamp. The workbook stores dates and energy as Excel values. Dates before 1900 use ISO text so Excel can display them. Missing figures stay blank and both sheets have frozen headers. Populated sheets contain filterable Excel tables. The attachment filename uses the plant slug, the two dates and a localized comparison suffix.
- Hourly figures open on a single day and on a direct link to a day. A multi-day range with daily figures starts with hourly figures collapsed. When only hourly forecasts are available, the hourly table opens. The day picker selects among days with hours. The table shows local time, actual and forecast generation, and their signed difference in MWh.
- `GET /api/tenants/{t}/regions/{r}/plants/{p}/performance/` -> `pyracast.plants.api.PerformanceView.get` -> `pyracast.plants.performance.plant_production_comparison`. The view validates `PerformanceQuery` (`start_date`, `end_date`, `forecast_time`) before calling the application function. Workspace administrators and viewers use this read.

## Sequence

```mermaid
sequenceDiagram
    participant UI as Comparison
    participant API as Performance view
    participant Read as Production comparison
    participant DB as PostgreSQL
    UI->>API: Request a past range and optional update time
    API->>Read: Validate access and query in one snapshot
    Read->>DB: Read native production, live issue choices and eligible past-day estimates
    Read->>DB: Load the selected forecast records
    Read-->>API: Daily matches, hourly matches and accuracy figures
    API-->>UI: Comparison envelope
```

## Tables touched

| Tables | Use |
| --- | --- |
| `accounts_membership`, `regions_region`, `plants_plant`, `plants_plantconfiguration`, `connections_sitebinding` | Authorize and resolve the plant and local dates. |
| `plants_productionobservation`, `metering_epiassnapshot`, `incidents_incidentrevision` | Read effective production and its outage evidence. |
| `plants_methodissue` | Resolve eligible update times, live issues and past-day estimates. |

## Rules and invariants

- The read uses one read-only snapshot and one clock. Date bounds use the plant's zone. Supply both inclusive dates or omit both for yesterday. The end must precede today and stay within one inclusive calendar year. A March 1 start may end the following February 28 or 29. A February 29 start may end the following February 28.
- `production.native_production_days` selects actual meter figures. The configured daylight must be covered for a complete measured daily total. A valid zero is a value. A complete measured day and complete forecast day are required for a daily score.
- Each day offers live paid issues made by the read time and strictly before the day's cutoff. Automatic selects the latest eligible day-ahead issue, then the newest eligible older issue. Before the first eligible live day it selects the newest paid past-day estimate already calculated for that date. A requested `forecast_time` uses an eligible day-ahead issue or estimate with that local slot time. The API supplies the distinct eligible times in `forecast_times` and echoes the chosen `forecast_time`.
- A range reads `plants_methodissue` in up to three statements. The two option queries read live summaries and eligible retrospective reference slots. The third query loads figures for the selected records.
- A scored day gives the measured and predicted generation in MWh, signed difference, provisional status and any hourly figures. `forecast_slot_at` gives the selected forecast's reference slot. Live publications also supply `issue` with their actual publication timestamp. An incomplete measured day is `incomplete_or_invalid_day` regardless of forecast availability. A complete measured day without an eligible forecast is `forecast_not_available` in Automatic and `no_forecast_at_time` for a chosen time. With complete measurements, an unreadable forecast or a live issue's invalid frozen outage scenario is `invalid_forecast_data`.
- Scores use the normal forecast before outage adjustments. Hourly forecasts cover intervals overlapping daylight. A complete set of valid meter slots supplies an hour's actual production. Hours can be compared even when the day's measured total is incomplete. An hour with a missing actual or forecast has no error.
- The response gives matched day and hour counts, daily MAE, daily signed bias, sum of absolute daily errors divided by matched measured generation, and hourly MAE across matched hours. Metrics without sufficient values are null.

## Authorization

A signed-in workspace administrator or viewer may read a plant through its tenant and active location. Membership is checked again inside the read snapshot. Missing authentication receives 401, missing membership 403, and an unknown or foreign location or plant 404.

## Failure paths

| Condition | Result |
| --- | --- |
| Unknown query key, invalid date range or a time the range does not offer | 400 `invalid_request` |
| A candidate's summary cannot be decoded by `issued_forecasts.issue_options` | Log `forecast_read_fault` and omit the candidate from the offered options. |
| The chosen issue or its frozen outage cannot be decoded | Log `forecast_read_fault` and mark the day `invalid_forecast_data`. The single-day Forecast read for that chosen issue answers 400 `calculation_out_of_range`. |
| Production input for the range cannot be decoded | 400 `calculation_out_of_range` |
| The shared 60-per-minute forecast budget is spent | 429 `throttled` |

## Tests

- `tests/test_method_only_reads.py`, `test_method_only_schema.py` and `test_issued_comparison.py` exercise the forecast source, date and time choices, both workspace roles, score reasons, hourly differences and query ceilings on PostgreSQL.
- `tests/test_production_comparison.py` covers matched-day accuracy, signed errors and finite figures for large measured totals. `tests/test_forecast_read_contract.py` pins the response envelope to the published schema.
- `web/tests/production-comparison.spec.ts`, `comparison-time.spec.ts`, `hourly-comparison.spec.ts` and `exports.spec.ts` cover the controls, scores and downloads. `tests/test_comparison_workbook.py` covers Excel files and the download endpoint.
