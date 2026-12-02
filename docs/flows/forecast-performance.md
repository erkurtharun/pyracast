# Compare measured production with forecasts

A workspace member opens Production > Comparison on a plant and chooses a date range of past days. The screen shows daily and hourly accuracy, actual production beside the scored forecast, and reasons for days not compared. Only issued forecasts are eligible. The read writes only session bookkeeping and makes no provider call.

## Entry points

- Screen: `web/src/features/forecast/forecast-performance.tsx` `ForecastPerformance` (form, forecast time and `useApiQuery` without polling) and `PerformanceResults`, loaded on demand and mounted by `features/plant/workspace/production-section.tsx` `ProductionSection` on tab `production`, view `comparison`, keyed by configuration id.
- Form. The date fields accept ranges of 1 to 90 days between the plant's day 366 days ago and yesterday. The first read uses the API defaults. Show writes the range to `start` and `end` beside `view=comparison`. Date edits apply on Show. "Up to 90 days." describes both date inputs. Forecast time appears when at least two update times are offered or a time is chosen. A time choice applies immediately to the loaded range and sends `time` as `forecast_time`. Both controls replace the current address, preserving the Actual production date. A refusal clears its parameters when navigation is settled and the refused request still matches the address. A refused range restores the default range and Automatic. When the focused time select disappears after choosing Automatic, focus returns to Show.
- Results show "Absolute error as % of production", "Days compared", "Average daily error" and "Average daily difference" with its sign and direction. If any day has hours, a third row shows "Average hourly error" and "Hours compared". When a compared day has `provisional_production`, it reads "Provisional" and the results note that they include provisional production values.
- "Days not compared" follows the figures when `requested_days - matched_days` is greater than zero. It lists reasons and dates and opens by default when no day was compared.
- "Download daily CSV" exports the shown range. "Download hourly CSV" appears when the answer contains hours and exports all listed hours in the range. The buttons sit together at the start of the toolbar and use `CsvDownload` (file names and columns in [csv-export](csv-export.md)).
- `HourlyComparison` opens above "Days compared" and shows the newest day with hours first. The table shows Time, Actual (MWh), Forecast (MWh) and Forecast − actual (MWh). The caption shares the daily row's date and scored forecast update date and time. Missing values and the hourly error figure with no complete hours show a dash. The Day select appears when at least two days have hours or the address names a day the answer does not offer. In the latter case the address keeps that day and a dated no-data message takes the place of the table. Choosing the sole offered day moves focus from the disappearing select to the table.
- "Days compared" is open by default. Its chart is `DailyAccuracyChart`, and its table shows Date, Actual (MWh), Forecast (MWh) and Forecast − actual (MWh) for the range. Provisional production is marked under the date. The difference shows a plus for positive values, a minus for negative values and a dash for missing values, as in the hourly table.
- Both tables wrap headings between words and show all four columns together at phone widths of 390 px and above in English and Turkish.
- `GET /api/tenants/{t}/regions/{r}/plants/{p}/performance/` -> `pyracast.plants.api.PerformanceView.get` -> `pyracast.plants.performance.plant_production_comparison`. The view validates `PerformanceQuery` (`start_date`, `end_date`, `forecast_time`) before calling the application function. Workspace administrators and viewers use this read.

## Selection and scores

- The read uses one read-only snapshot and one clock. Date bounds use the plant's zone. Supply both dates or omit both for the 30 days ending yesterday. The range accepts 1 to 90 days from today − 366 through yesterday.
- `production.native_production_days` selects actual meter figures. The configured daylight must be covered for a complete measured daily total. A valid zero is a value. A complete measured day and complete forecast day are required for a daily score.
- `issue_choice.chosen_days` applies the day's published series and selects live issues issued before the target day's cutoff. Automatic uses the Forecast screen's Automatic selection. The selected `forecast_time` uses the eligible issue at that local update time. The API offers the distinct eligible times in `forecast_times` and echoes the chosen `forecast_time`.
- A scored day gives the measured and predicted generation in MWh, signed difference, the issue's `slot_at` and `issued_at`, selection `rule`, provisional status and any hourly figures. A day without an eligible issue is `forecast_not_available` in Automatic and `no_forecast_at_time` for a chosen time. An unreadable issue or outage scenario is `invalid_forecast_data`. An incomplete measured day is `incomplete_or_invalid_day`.
- Scores use the normal forecast before outage adjustments. An offered hour overlaps daylight. Actual native slots must tile the hour without invalid values. A missing actual or predicted figure has no error. Provisional hours are marked, and a missing or unmatched day has no hourly figures.
- The response gives matched day and hour counts, daily MAE, daily signed bias, sum of absolute daily errors divided by matched measured generation, and hourly MAE across matched hours. Metrics without sufficient values are null.

## Authorization and failures

A signed-in workspace administrator or viewer may read a plant through its tenant and active location. Membership is checked again inside the read snapshot. Unknown query keys such as `data_source`, an invalid date range, or a time the range does not offer receive 400 `invalid_request`. Missing authentication receives 401, missing membership 403, and an unknown or foreign location or plant 404. The read shares the per-user forecast budget of 60 reads per minute and returns 429 when spent.

## Verification

- `tests/test_method_only_reads.py`, `test_method_only_schema.py` and `test_issued_comparison.py` exercise the forecast source, date and time choices, both workspace roles, score reasons, hourly differences and query ceilings on PostgreSQL.
- `web/tests/production-comparison.spec.ts`, `forecast-time.spec.ts` and `exports.spec.ts` cover the form, labels, scores and downloads.
