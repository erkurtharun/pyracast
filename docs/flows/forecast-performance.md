# Compare measured production with forecasts

A workspace member opens Production > Comparison on a plant and chooses a date range of past days. The screen shows daily and hourly accuracy, actual production beside the scored forecast, and reasons for days not compared. The read writes only session bookkeeping and makes no provider call.

## Entry points

- Screen: `web/src/features/forecast/forecast-performance.tsx` `ForecastPerformance` (form, forecast time and `useApiQuery` without polling) and `PerformanceResults`, loaded on demand and mounted by `features/plant/workspace/production-section.tsx` `ProductionSection` on tab `production`, view `comparison`, keyed by configuration id.
- Form. The date fields accept ranges of 1 to 90 days between the plant's day 366 days ago and yesterday. The first read uses the API defaults. Show writes the range to `start` and `end` beside `view=comparison`. Date edits apply on Show. "Up to 90 days." describes both date inputs. Forecast time appears when at least two update times are offered or a time is chosen. A time choice applies immediately to the loaded range and sends `time` as `forecast_time`. Both controls replace the current address, preserving the Actual production date. A refusal clears its parameters when navigation is settled and the refused request still matches the address. A refused range restores the default range and Automatic. When the focused time select disappears after choosing Automatic, focus returns to Show.
- Results show "Absolute error as % of production", "Days compared", "Average daily error" and "Average daily difference" with its sign and direction. If any day has hours, a third row shows "Average hourly error" and "Hours compared". When a compared day has `provisional_production`, it reads "Provisional" and the results note that they include provisional production values.
- "Days not compared" follows the figures when `requested_days - matched_days` is greater than zero. It lists reasons and dates and opens by default when no day was compared.
- "Download daily CSV" exports the shown range. "Download hourly CSV" appears when the answer contains hours and exports all listed hours in the range. The buttons sit together at the start of the toolbar and use `CsvDownload` (file names and columns in [csv-export](csv-export.md)).
- `HourlyComparison` opens above "Days compared" and shows the newest day with hours first. The table shows Time, Actual (MWh), Forecast (MWh) and Forecast − actual (MWh). The caption shares the daily row's date and scored forecast update date and time. Missing values and the hourly error figure with no complete hours show a dash. The Day select appears when at least two days have hours or the address names a day the answer does not offer. In the latter case the address keeps that day and a dated no-data message takes the place of the table. Choosing the sole offered day moves focus from the disappearing select to the table.
- "Days compared" is open by default. Its chart is `DailyAccuracyChart`, and its table shows Date, Actual (MWh), Forecast (MWh) and Forecast − actual (MWh) for the range. Provisional production is marked under the date. The difference shows a plus for positive values, a minus for negative values and a dash for missing values, as in the hourly table.
- Both tables wrap headings between words and show all four columns together at phone widths of 390 px and above in English and Turkish.
- `GET /api/tenants/{t}/regions/{r}/plants/{p}/performance/` -> `pyracast.plants.api.PerformanceView.get` -> `pyracast.plants.performance.plant_production_comparison`. The view validates `PerformanceQuery` (`start_date`, `end_date`, `data_source`, `forecast_time`) before calling the application function. `data_source` defaults to `forecast` and also accepts `satellite`. Workspace administrators and viewers use this read.

## Sequence

```mermaid
sequenceDiagram
    actor U as Member
    participant F as ForecastPerformance
    participant V as PerformanceView
    participant O as plant_production_comparison
    participant DB as PostgreSQL
    U->>F: "range, Show, or choose a forecast time"
    F->>V: "GET performance/ with query"
    alt "same session busy over 5 s (middleware, view not run)"
        V-->>F: "429 session_busy, Retry-After 1"
    else "no session"
        V-->>F: "401 not_authenticated"
    else "not a member"
        V-->>F: "403 membership_required"
    else "forecast budget used up"
        V-->>F: "429 throttled"
    else "location or plant not found"
        V->>DB: "membership, region, plant"
        V-->>F: "404 not_found"
    else "invalid query"
        V-->>F: "400 invalid_request"
    else "valid query"
        V->>O: "scope and validated values"
        O->>DB: "open read-only snapshot, check membership, load active region and plant"
        alt "range refused"
            O-->>V: "ValidationError"
            V-->>F: "400 invalid_request"
        else "range accepted"
            O->>DB: "current configuration, production of the range, one selection"
            alt "forecast"
                O->>DB: "series, eligible summaries and picked issues for the range"
                opt "Automatic range contains dates on Solcast"
                    O->>DB: "saved forecasts from first to last Solcast day, one read"
                end
            else "satellite"
                O->>DB: "declarations, satellite candidates of their locations, calibration timeline, identity evidence"
            end
            O->>O: "per day: figure, difference or reason, and eligible daylight hours"
            O-->>V: "days and daily and hourly accuracy"
            V-->>F: "200 JSON, provider names stripped"
        end
    end
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `django_session`, `usersessions_usersession` | R/W | `SessionLifetime` records activity at most once per 60 s; other requests only read the session |
| `accounts_membership`, `regions_region`, `plants_plant`, `plants_plantsubmission` | R | Membership, active region of the tenant (its zone counts the plant's days), plant of that region (joined with its submission) |
| `plants_plantconfiguration`, `connections_sitebinding`, `connections_provideraccount` | R | Current configuration and binding (zone and location of the production days); for satellite data every declaration of the plant |
| `plants_productionobservation`, `metering_epiasconnection`, `metering_epiassnapshot`, `metering_epiascollectionjob`, `incidents_plantincident`, `incidents_incidentrevision` | R | Production of the range under `MEASUREMENT_POLICY`; outage overlay; for satellite data the production identity of the calibrations |
| `plants_forecastissuance`, `forecasts_forecastsnapshot`, `forecasts_collectionjob` | R | Forecast reads saved forecasts from the first to the last Solcast day and the approval job of each binding. The query omits snapshot payload columns. |
| `plants_publishedseries`, `plants_methodissue` | R | Forecast: series of each day in the range and eligible hourly method issues |
| `forecasts_forecastsnapshot`, `forecasts_collectionjob`, `forecasts_referencecapacitynormalization`, `plants_calibrationactivation`, `plants_calibrationrun` | R | Satellite: archived actual candidates of every location the declarations use, with their normalization lineage; the calibration timeline |

## Authorization

- Route policy: `ROUTE_POLICIES` in `pyracast.api.permissions` marks the route member access with the `forecast` throttle; `RoutePolicy` runs before the view. Any role reads. `ScopedView.plant_queryset` then requires the region in the URL tenant, not trashed, and the plant in the region; the query is validated only after that, so an outsider gets 403 before any 400.
- The response passes `CustomerJSONRenderer` (`public_source_data`), which drops provider-named keys and rewrites technical strings; `PerformanceOutput` serializes the answer and documents the schema.

## Failure paths

| Condition | Result |
| --- | --- |
| Same session has another request running for over 5 s (middleware, before the view) | 429 `session_busy`, `Retry-After: 1`; the client waits at most 2 s and repeats once |
| No session | 401 `not_authenticated` with `WWW-Authenticate: Session` |
| Not a member | 403 `membership_required` |
| More than 60 reads a minute in the `forecast` scope (shared with both forecast reads) | 429 `throttled` with `retry_after` |
| Location unknown, of another tenant or trashed; plant not in it | 404 `not_found` |
| Unknown query key, bad date, a source other than `forecast` or `satellite`, a blank or repeated `data_source` | 400 `invalid_request` with `fields`, or a message for an unknown key |
| One date only | 400 `invalid_request` with "Enter both the start and the end date." |
| Range outside 1 to 90 days, starting before today - 366 or ending today or later | 400 `invalid_request` with the `start_date` field |
| A stored outage revision of the range cannot be decoded | 400 `calculation_out_of_range`; one `forecast_read_fault` warning (step `production`) naming the record |
| No current configuration | 200, `configuration_id` null, every day `incomplete_or_invalid_day` |
| Day without a production total (daylight not covered) | Not compared: `incomplete_or_invalid_day`, whatever the figure |
| Blank, repeated, malformed or unoffered `forecast_time`, or time requested with `satellite` | 400 `invalid_request` with the `forecast_time` field |
| Day without a saved forecast; without satellite data | Not compared: `forecast_not_available`; `estimated_actuals_not_available` |
| Day whose saved forecasts all cannot be decoded (one `forecast_read_fault` warning each, step `candidates`), whose picked method issue, frozen scenario or satellite data cannot be decoded (one warning, step `performance`), or whose figure has no complete daylight total | Not compared: `invalid_forecast_data`; the other days are still compared |
| A matched issued day's hourly calculation fails, including overlapping listed intervals | The day keeps its daily figures and has empty `hours`, with one `forecast_read_fault` warning (step `performance`). Other days keep their hours |
| `local_day_bounds` or `daylight_window` raises for a local date the timezone skips | 500 `server_error` with `request_id`: outside the per-day guard. Read from code, not reproduced |
| Statement over 60 s | 503 `request_timeout` with `request_id` |
| First request fails in the browser | Error `Notice` with the API message |
| Later request for the same query fails | Previous result kept with a "Could not refresh" alert and a retry |

## Rules and invariants

- The request reads domain data in a repeatable-read, read-only transaction without row locks. One `now` pins every "known by" filter. Past days are counted from the plant's day in its region's zone (`plants.production.plant_today`), as in the forecast read; each day's production bounds and daylight use the current binding's zone (the region's without a configuration), which the answer names as `timezone`. Without dates the range is the 30 days ending yesterday.
- Actual production is the day total of `plants.production.native_production_days` (`MEASUREMENT_POLICY`), read once for the range: null unless every daylight window is covered (the whole day on a polar night), so a missing day never becomes a zero error while a day of zero production is compared. `provisional_production` marks a day that rests on an EPİAŞ real-time hour.
- The forecast figure is the complete daylight total before outage adjustments, at 60 minutes (`forecasts.selection.day_total`). Automatic uses the Forecast screen's Automatic choice, including its fallback and its saved forecasts. On a method day `plants.issue_choice.chosen_days` selects it from the eligible issues and the day carries the scored `issue`. Satellite figures use `plants.satellite_data`. A method day without an eligible issue has `forecast_not_available`. A damaged chosen payload or one without a comparable total has `invalid_forecast_data`.
- `forecast_times` contains distinct plant-local `HH:MM` values from eligible day-ahead issue slots, newest clock time first. `forecast_time` echoes the chosen time and is null in Automatic. Each day carries the pick's nullable `rule`. At a chosen time only the newest eligible day-ahead issue at that clock time can score. A day without one has `no_forecast_at_time` when production is complete.
- A day is `matched` when both totals exist; `error_mwh` is figure minus actual. `relative_error` is the sum of absolute daily errors over the actual production of the matched days (null when that is zero); `daily_mae_mwh` and `daily_bias_mwh` are the mean absolute and mean signed daily error. `forecast_id` and `calibration_id` name what the figure came from.
- A figure source is a saved forecast with its calibration ID, an issue, or a satellite figure with its calibration ID. A method figure carries `issue` and null `forecast_id` and `calibration_id`.
- Each matched issue day lists the scored forecast's one-hour intervals that overlap daylight. The forecast is the stored energy before outage adjustments. The actual is the sum of effective native meter slots that tile the full hour without gaps or invalid values. Complete zero and outage values count. An hour with an actual that uses any provisional slot is provisional. A missing value leaves that hour's difference null. Unmatched days, saved forecasts, satellite days and days without daylight windows have empty `hours`.
- `matched_hours` counts hours with both an actual and a forecast. `hourly_mae_mwh` is the mean absolute difference across those hours in MWh, or null when there are none. The calculations reuse the decoded issue and the range's native meter slots, with no additional database statements.
- `production_comparison` uses up to six queries for forecasts on Solcast and up to eight for a range on the method. Publication, eligible issue summaries and picked issues each take at most one query for the range. Satellite takes up to ten queries. The calibration identity evidence is scoped to its pinned IDs, configuration, source kinds and the plant's EPİAŞ connection.
- The heading shows "Closest to actual of recent forecasts" when every compared day was picked by `closest_to_production`. The table and CSV use the scored issue's update slot.
- The frontend derives the request from the address and caches results per request. Selecting an hourly day replaces `day` in the Comparison address without a request. Reload and forecast time changes keep the selected day. Show clears it. Once navigation settles on the refused address, a refused time clears that choice and a refused range clears both dates, the time and the selected day. Loading retains the last offered times and shows a status line. Downloads use the shown answer.

## Tests

- `tests/test_production_comparison.py`: each compared day equals the forecast read of that day and source (Automatic for Forecast), reasons, accuracy, a calibrated satellite day, a day of zero production, a saved forecast or satellite day without a complete daylight total, a fixed query ceiling for 10 and 90 days, access (401, 403, 404), the range and refused keys and values. `tests/test_forecast_choice.py`: real-time production compared with the saved forecast nearest to it; Best against Automatic. `tests/test_forecast_read_faults.py`: one damaged day leaves the others compared. `tests/test_forecast_contract.py` and `tests/test_forecast_read_contract.py`: the schema and the documented envelope. `tests/test_route_policy.py`, `tests/test_api_throttling.py`: access and budget.
- `tests/test_issued_comparison.py` covers Automatic and chosen-time issues, daylight hours, empty hours on ineligible days, daily figures preserved with overlapping hours, the hourly mean weighted by hour count, translated refusals and the range statement budget. `tests/test_compared_hours.py` covers daylight boundaries, repeated intervals, exact meter coverage, missing values, zeros, outages, provisional slots, clock changes and the range-wide hourly error.
- `web/tests/comparison-time.spec.ts` covers forecast time. `web/tests/hourly-comparison.spec.ts` covers the default-open table, the selected day and its focus handoff, a refused range clearing the selected day, no-data states, exact hourly error text, keyboard order, phone layout in both languages, whole Turkish header words at 390 px and adjacent downloads at desktop width.
- `web/tests/production-comparison.spec.ts` covers a published forecast beside actual production, the range limit on both dates, the signed daily difference, provisional status, the missing-days section, and the reasons, hourly table and hourly download retained after a failed refresh. `web/tests/workspace.spec.ts` covers loading, the daily CSV, metrics and the selected range. `web/tests/exports.spec.ts` covers both comparison file kinds in both languages. `web/tests/outages.spec.ts` stubs the endpoint.
- `tests/test_solar.py` pins the daylight windows behind every day: Turkish locations bit-identical over a year, every horizon crossing at New York, Kolkata, Tromsø, the North Pole and near both poles, daylight and nights shorter than the scan step down to a few seconds, a sunset at the start of the day, Astral events within a second of midnight kept by exactly one day, a late Astral event replaced by the crossing, Astral events the scan contradicts at high latitudes, and a property over every latitude against a sampled zenith.
- Gaps: no polar location through this route, no test of the 500 paths, no test against the real API.
