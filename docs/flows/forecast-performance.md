# Compare measured production with forecasts

A workspace member opens Production > Comparison on a plant and chooses a date range of past days. The screen shows daily and hourly accuracy, actual production beside the scored forecast, and reasons for days not compared. Only issued forecasts are eligible. The read writes only session bookkeeping and makes no provider call.

## Entry points

- Screen: `web/src/features/forecast/forecast-performance.tsx` `ForecastPerformance` (form, forecast time and `useApiQuery` without polling) and `PerformanceResults`, loaded on demand and mounted by `features/plant/workspace/production-section.tsx` `ProductionSection` on tab `production`, view `comparison`, keyed by configuration id.
- Form. The date fields accept ranges of 1 to 90 days between the plant's day 366 days ago and yesterday. The first read uses the API defaults. Show writes the range to `start` and `end` beside `view=comparison`. Date edits apply on Show. "Up to 90 days." describes both date inputs. Forecast time appears when at least two update times are offered or a time is chosen. A time choice applies immediately to the loaded range and sends `time` as `forecast_time`. Both controls replace the current address, preserving the Actual production date. A refusal clears its parameters when navigation is settled and the refused request still matches the address. A refused range restores the default range and Automatic. When the focused time select disappears after choosing Automatic, focus returns to Show.
- Results show "Absolute error as % of production", "Days compared", "Average daily error" and "Average daily difference" with its sign and direction. If any day has hours, a third row shows "Average hourly error" and "Hours compared". When a compared day has `provisional_production`, it reads "Provisional" and the results note that they include provisional production values.
- "Days not compared" follows the figures when `requested_days - matched_days` is greater than zero. It lists reasons and dates and opens by default when no day was compared.
- With zero days compared, Automatic shows “No forecast to compare for these dates.” when no day carries an issue or an `invalid_forecast_data` reason. Other zero-match results, including a chosen forecast time, show “No day in this date range can be compared.”
- "Download daily CSV" exports the shown range. "Download hourly CSV" appears when the answer contains hours and exports all listed hours in the range. The buttons sit together at the start of the toolbar and use `CsvDownload` (file names and columns in [csv-export](csv-export.md)).
- `HourlyComparison` opens above "Days compared" and shows the newest day with hours first. The table shows Time, Actual (MWh), Forecast (MWh) and Forecast − actual (MWh). The caption shares the daily row's date and scored forecast update date and time. Missing values and the hourly error figure with no complete hours show a dash. The Day select appears when at least two days have hours or the address names a day the answer does not offer. In the latter case the address keeps that day and a dated no-data message takes the place of the table. Choosing the sole offered day moves focus from the disappearing select to the table.
- "Days compared" is open by default. Its chart is `DailyAccuracyChart`, and its table shows Date, Actual (MWh), Forecast (MWh) and Forecast − actual (MWh) for the range. Provisional production is marked under the date. The difference shows a plus for positive values, a minus for negative values and a dash for missing values, as in the hourly table.
- Both tables wrap headings between words and show all four columns together at phone widths of 390 px and above in English and Turkish.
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
    Read->>DB: Read native production and published issue choices
    Read->>DB: Load the selected issues
    Read-->>API: Daily matches, hourly matches and accuracy figures
    API-->>UI: Comparison envelope
```

## Tables touched

| Tables | Use |
| --- | --- |
| `accounts_membership`, `regions_region`, `plants_plant`, `plants_plantconfiguration`, `connections_sitebinding` | Authorize and resolve the plant and local dates. |
| `plants_productionobservation`, `metering_epiassnapshot`, `incidents_incidentrevision` | Read effective production and its outage evidence. |
| `plants_publishedseries`, `plants_methodissue` | Resolve the published series, eligible update times and frozen issues. |

## Rules and invariants

- The read uses one read-only snapshot and one clock. Date bounds use the plant's zone. Supply both dates or omit both for the 30 days ending yesterday. The range accepts 1 to 90 days from today − 366 through yesterday.
- `production.native_production_days` selects actual meter figures. The configured daylight must be covered for a complete measured daily total. A valid zero is a value. A complete measured day and complete forecast day are required for a daily score.
- `issue_choice.chosen_days` considers each day's eligible live paid issues made by the read time and strictly before that day's cutoff. Automatic uses the Forecast screen's Automatic selection. A requested `forecast_time` selects the eligible issue at that local update time. The API offers the distinct eligible times in `forecast_times` and echoes the chosen `forecast_time`.
- Estimates calculated afterwards are available through the Forecast day read. Comparison scores and exports eligible live issues only.
- A range with selected issues reads `plants_methodissue` in two statements, one for the options and one for the selected issues.
- A scored day gives the measured and predicted generation in MWh, signed difference, the issue's `slot_at` and `issued_at`, selection `rule`, provisional status and any hourly figures. An incomplete measured day is `incomplete_or_invalid_day` regardless of forecast availability. A complete measured day without an eligible issue is `forecast_not_available` in Automatic and `no_forecast_at_time` for a chosen time. With complete measurements, an unreadable issue or outage scenario is `invalid_forecast_data`.
- The heading shows "Closest to actual of recent forecasts" only when each matched day had at least two usable totals competing against measured production. Days with one usable total still contribute their figures and scores.
- Scores use the normal forecast before outage adjustments. An offered hour overlaps daylight. Actual native slots must tile the hour without invalid values. A missing actual or predicted figure has no error. Provisional hours are marked, and a missing or unmatched day has no hourly figures.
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
- `web/tests/production-comparison.spec.ts`, `forecast-time.spec.ts` and `exports.spec.ts` cover the form, labels, scores and downloads.
