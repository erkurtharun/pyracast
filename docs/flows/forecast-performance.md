# Compare measured production with forecasts

A workspace member opens Production > Comparison on a plant and chooses a date range of past days. The screen shows daily and hourly accuracy, actual production beside the scored forecast, and reasons for days not compared. Automatic scores the live forecast shown in the Forecast section for each day. Before the first live day, it scores the newest past-day estimate calculated by the read time. The read writes only session bookkeeping and makes no provider call.

## Entry points

- The comparison uses First KGÜP from EPİAŞ as the plant plan for regions in Europe/Istanbul. Other regions receive `not_applicable` for automatic plan comparisons. Missing official days stay missing.
- The company CSV archive is a separate API workflow. An administrator can import the company's hourly CSV with delivery start, submission time (both with UTC offsets) and planned MWh. The optional reference identifies the original schedule. Up to 2,000 hours can be imported together. Identical revisions can be resubmitted, including to add missing contract rates. A conflicting schedule at the same submission time is refused atomically.
- EPİAŞ First KGÜP contains hourly values for the initial production program. The response carries delivery timestamps; the comparison records its own retrieval time. It uses a fixed **forecast comparison cutoff at 12:00 Europe/Istanbul on the day before delivery**. This product rule applies even when the original KGÜP submission time is unknown. The ordinary day-ahead bid deadline is 12:30 and the published DGP schedule submission deadline is 15:30. [Day-ahead market timeline](https://www.epias.com.tr/gun-oncesi-piyasasi/surecler/), [production schedule timeline](https://www.epias.com.tr/dgp-sureci/), and [Transparency API contract](https://seffaflik.epias.com.tr/electricity-service/technical/tr/index.html).
- The company CSV monetary scenario uses supplied shortfall and surplus costs per MWh for the same net-export hours, including signed credits. The result measures the difference in modeled deviation charges for one plant. Portfolio positions and other transactions enter the firm's financial settlement. [EPİAŞ imbalance settlement](https://www.epias.com.tr/uzlastirma/enerji-dengesizliklerinin-uzlastirmasi/).
- The workbook adds plant plan columns when an archived official plan is available for the period. The Plan comparison sheet appears for matched hours and shows the hour, Actual, Pyracast, Plant plan (KGÜP) and Forecast time. It uses the plan comparison's forecast. Explicit plan sheets preserve the cutoff, timing and historical simulation notes.

- `ForecastPerformance` opens on Latest compared day, the newest scored day in the past seven local days or yesterday when none scored. This preset leaves dates out of the address. The result line shows the returned dates and the selected forecast time for a single day.
- The date range selector also offers Last 7 days, Last 30 days, Last calendar month and a custom range. Rolling presets end on the latest completed local day. Presets apply immediately. Custom dates apply together and can span up to one inclusive calendar year. Applying them closes the editor and displays the chosen dates. The address stores explicit dates and the optional forecast time.
- Forecast time offers Automatic and the available reference times when there is a choice. A time change applies to the displayed dates. Switching date ranges resets the time to Automatic.
- The results lead with average hourly error in MW and the number of paired hours, then daily error rate for scored days. The single-day view shows actual generation, forecast generation and their signed difference in MWh. Multi-day ranges also show absolute daily errors and a daily table with up to 30 rows per page. Its columns are Date, Actual, Pyracast, Plant plan (KGÜP) when available, Forecast − actual and Forecast time. The date cell carries any provisional mark. For two to seven days, the chart labels each date and its error and sits beside the table when space permits. Missing values display as a dash.
- When no day scores and all days share a reason, the screen shows that reason once. Mixed reasons appear in an open list. When some days score, the list starts folded. A notice identifies ranges containing provisional measurements, and the daily table marks the affected dates.
- Download Excel appears when a day supplies a daily total or hourly values. It sends the displayed dates and forecast time to `GET /api/tenants/{t}/regions/{r}/plants/{p}/performance/export/`. The endpoint uses the same authorized, throttled comparison read. The localized workbook includes one daily row per requested day and one hourly row per listed interval.
- Daily and hourly sheets show the date or interval, Actual, Pyracast, Plant plan (KGÜP) when available, Forecast − actual and Forecast time. Times use the production time zone. When clocks change, affected cells show the UTC offset alongside the local time. Dates and energy are native Excel values, with ISO text for dates before 1900. Missing figures stay blank. Both sheets have frozen headers and populated sheets have filterable tables. The filename identifies the plant and date range.
- The hourly table opens for every range. The day picker selects among days with hours. It includes daylight hours from either the ordinary forecast or First KGÜP, and the plan column includes its MWh unit. On a range the visible caption names the selected day and labels its forecast time when available. For a single day the result line labels the forecast time when available, and the screen-reader caption names the day. Hourly intervals stay on one line. Horizontal scrolling stays inside the table region, which can receive keyboard focus when its table overflows.
- `GET /api/tenants/{t}/regions/{r}/plants/{p}/performance/` -> `pyracast.plants.api.PerformanceView.get` -> `pyracast.plants.performance.plant_production_comparison`. The view validates dates, forecast time, plan source and plan mode. Workspace administrators and viewers use this read.
- A single-day plan verdict names the plan's forecast time when the day's forecast time is absent or refers to a different instant. An unmapped plant or a set of plan days without a confirmed common measurement basis has no verdict card. Available plan values still appear in the totals and tables.
- The screen and its export request `plan_mode=automatic` for the First KGÜP comparison. The same `forecast_time` applies to both forecast choices. With the API's existing `plan_mode=live` default or explicit `historical` mode, `plan_source=epias_first_kgup|company` selects the dataset, including in Excel. If those modes omit the source, stored official hours take priority, with company records as a fallback. Both modes are independent of `forecast_time`.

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
| `plants_plantproductionplan`, `plants_plantproductionplanhour` | Read the company's original forward plan and any supplied scenario rates. |
| `metering_officialschedulemapping`, `metering_officialschedulesnapshot`, `metering_officialschedulehour` | Read the plant's official EPİAŞ schedule and its retrieval evidence. |

## Rules and invariants

- The read uses one read-only snapshot and one clock. Date bounds use the plant's zone. Omit both dates to return the latest day with a measured and forecast total among the seven days ending yesterday. A forecast time restricts scoring to that slot. If no day scores, the read falls back to yesterday. The picked day's options, scores and plan figures form the response. Explicit bounds are inclusive, must end before today and can span up to one calendar year. A March 1 start may end the following February 28 or 29. A February 29 start may end the following February 28.
- `production.native_production_days` selects actual meter figures. The configured daylight must be covered for a complete measured daily total. A valid zero is a value. A complete measured day and complete forecast day are required for a daily score.
- Each day offers live paid issues made by the read time and strictly before the day's cutoff. Of issues published from the previous day's first daylight up to that cutoff, Automatic selects the one closest to complete measured production, with the newest winning ties at watt-hour precision. Local midnight is the cutoff on a day without daylight. Without comparable totals Automatic uses the newest day-ahead issue, then the newest eligible older issue. Before the first eligible live day it can use the newest paid past-day estimate already calculated for that date. A requested `forecast_time` uses an eligible day-ahead issue or estimate with that local slot time. The API supplies the distinct eligible times in `forecast_times` and echoes the chosen `forecast_time`.
- The forecast accuracy read uses up to three method issue queries to read live options, retrospective options and the chosen figures. Both plan sources use bounded batch queries for plan hours, issue selection and historical provenance. Plan statements depend on the source and replay evidence for the returned dates.
- A scored day gives the measured and predicted generation in MWh, signed difference, provisional status and any hourly figures. `forecast_slot_at` gives the selected forecast's reference slot. Live publications also supply `issue` with their actual publication timestamp. An incomplete measured day is `incomplete_or_invalid_day` regardless of forecast availability. A complete measured day without an eligible forecast is `forecast_not_available` in Automatic and `no_forecast_at_time` for a chosen time. With complete measurements, an unreadable forecast or a live issue's invalid frozen outage scenario is `invalid_forecast_data`.
- Scores use the normal forecast before outage adjustments. Hourly forecasts cover intervals overlapping daylight. A complete set of valid meter slots supplies an hour's actual production. Hours can be compared even when the day's measured total is incomplete. An hour with a missing actual or forecast has no error.
- `daily_energy_difference_ratio` is the fraction displayed as the [daily error rate](../IRRADIANCE.md#forecast-evaluation). It is null when no days match or all matched forecasts and actuals are zero. The API also returns matched counts, daily MAE, signed daily bias, hourly MAE and `relative_error`, which uses measured generation as its denominator.
- First KGÜP reads the latest eligible stored retrieval for each day of the selected period. The automatic comparison applies the daily selection rule with measured production available at read time. Its live candidates must match the plant's metering basis and have been published by the market comparison cutoff, including 12:00. It uses the main daily pick when that pick qualifies, and otherwise selects the closest qualified day-ahead forecast with the same fallbacks. The main daily pick may have been published after the cutoff. Before the first eligible live day, it can use a verified past-day estimate with a reference slot by the cutoff. Days with either qualified source contribute on the same paired-hour basis.
- The company CSV uses each day's latest submission, its recorded submission time and metering basis. Explicit live mode uses the newest paid `open-blend-v2` issue published by the source's comparison cutoff. Official records leave `decision_at` empty and expose the fixed `comparison_cutoff_at` and actual `retrieved_at`. Three-way scores and matched totals require a verified common metering basis.
- Historical mode takes the latest eligible retrospective slot at or before the source cutoff. In both historical and automatic modes, `method_forecasts.plan_replay` verifies that the forecast has retained configuration provenance and archived named weather runs matching the recorded hashes, site and estimated model publication windows for the reference time. The report shows the reference slot, when the estimate was calculated and whether it assumed the earliest saved configuration. The replay can use final training meter and outage evidence pinned at the later request. See [retrospective-values](retrospective-values.md).
- Automatic reporting shows the official hours overlapping the plant's astronomical daylight, including the whole sunrise and sunset hours. Explicit live and historical reporting retains all supplied delivery hours. Both errors use the same UTC hours with a plan, a valid production value and an eligible Pyracast figure. The coverage denominator counts the supplied plan hours in scope. A missing value stays null and an explicit zero is a value. Both hourly mean absolute errors and both sums of absolute error use that same set. The reported reduction subtracts Pyracast's sum from the plan's sum and may be negative. Daily matched totals use those same hours. The complete plan total still uses every official hour in the local day.
- The company CSV financial scenario applies the supplied shortfall rate when planned or forecast energy exceeds delivery and the supplied surplus rate for the reverse. Workspace administrators receive a result when every matched hour has rates in one currency and the basis is grid delivery. Negative rates retain their direction. Positive savings mean the plan's modeled deviation cost exceeded Pyracast's modeled cost. First KGÜP reports energy and deviation only.

## Authorization

A signed-in workspace administrator or viewer may read a plant through its tenant and active location. The membership role inside the read snapshot determines access to modeled costs and savings. Viewer responses contain null monetary fields and a null financial scenario. Viewer workbooks omit cost and currency columns. Missing authentication receives 401, missing membership 403, and an unknown or foreign location or plant 404.

## Failure paths

| Condition | Result |
| --- | --- |
| Unknown query key, invalid date range or an unavailable time for the returned dates | 400 `invalid_request` |
| A candidate's summary cannot be decoded by `issued_forecasts.issue_options` | Log `forecast_read_fault` and omit the candidate from the offered options. |
| The chosen issue or its frozen outage cannot be decoded | Log `forecast_read_fault` and mark the day `invalid_forecast_data`. The single-day Forecast read for that chosen issue answers 400 `calculation_out_of_range`. |
| Production input for the range cannot be decoded | 400 `calculation_out_of_range` |
| The shared 60-per-minute forecast budget is spent | 429 `throttled` |

## Tests

- `tests/test_method_only_reads.py` and `test_method_only_schema.py` pin the forecast read and schema. `tests/test_issued_comparison.py` checks date and time choices, both workspace roles, score reasons and query ceilings on PostgreSQL. It verifies that the Forecast section and Comparison make the same Automatic pick and that daily and hourly figures follow that pick.
- `tests/test_production_comparison.py` covers latest scored-day selection, the seven-day fallback, signed errors and finite figures for large measured totals. `tests/test_forecast_read_contract.py` pins the response envelope to the published schema. `tests/test_comparison_costs_by_role.py` verifies monetary visibility in JSON and Excel for the workspace roles.
- `web/tests/production-comparison.spec.ts`, `comparison-time.spec.ts`, `hourly-comparison.spec.ts` and `plant-plan-comparison.spec.ts` cover date and time controls, stat order, the hourly disclosure, empty results, plan forecasts and missing measurement basis. `tests/test_comparison_workbook.py` verifies localized columns and the selected daily, hourly and plan figures.
- `tests/test_plan_comparison.py` covers First KGÜP source priority, the closest cutoff-qualified forecast, both forecast cutoffs, metering basis, Excel provenance, company decision timing, equal-hour scoring, historical replay, explicit zeros and missing rows, rate coverage and tenant isolation.
