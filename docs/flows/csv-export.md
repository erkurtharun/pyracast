# Download displayed data as CSV

A workspace administrator or viewer presses a download button on a plant screen. The browser builds a UTF-8 CSV from records the screen already loaded and saves it as a file. No request is made and the server never learns that an export happened.

## Entry points

- `web/src/ui/csv-download.tsx` `CsvDownload`: the only button; its click handler calls the export builder it was given (`build`, one per export in `web/src/lib/exports.ts`), resolves the column names and words of the file in the reader's language (`readable` in `web/src/lib/csv.ts`, with `CsvFile.*`, the `Enums` labels and `ForecastPerformance.reasons`) and encodes the result with `csvDocument`. No other CSV download exists in `web/src`. The plant that names every export comes from `ui/export-plant.tsx` (`ExportPlant`, provided by `PlantWorkspace`).
- Forecast tab: `ForecastSummary` calls `forecastExport` for issued figures and their outage scenario, when available. `RetrospectiveSummary` calls `retrospectiveExport` for a stored estimate. Both use “Download CSV.”
- Production tab, Comparison view: `features/forecast/forecast-performance.tsx` `PerformanceResults` uses `performanceExport` for "Download daily CSV" and `hourlyPerformanceExport` for "Download hourly CSV".
- Production tab, Actuals view: `features/production/production-history.tsx` `ProductionHistory` -> `productionExport`, shown once the day has loaded.
- Outages tab: `features/plant/outages.tsx` `Outages` -> `outagesExport`. Settings tab, Technical details view: `features/plant/workspace/settings-section.tsx` -> `plantExport`, always rendered below the configuration.
- Actors: workspace administrator and viewer alike. No button is gated by `useCanManageWorkspace`.

## Sequence

```mermaid
sequenceDiagram
    actor U as User
    participant S as Screen
    participant B as CsvDownload
    participant X as Export builder
    participant C as csvDocument
    participant W as Browser
    S->>S: "load records through the API (other flows)"
    alt "still loading, or first load failed"
        S-->>U: "status or error notice, no button"
    else "records ready, or a refresh failed with data kept"
        S-->>U: "render button, disabled while records reload"
    end
    U->>B: click
    B->>X: "build()"
    X-->>B: "file name, header, rows"
    B->>C: "header, rows"
    C->>C: "quote text, neutralise formula-like text, add BOM and CRLF"
    C-->>B: CSV string
    B->>W: "Blob, createObjectURL, hidden anchor click"
    W-->>U: file saved
    B->>W: "revokeObjectURL after 1 s"
    opt exception while building
        X--xB: "uncaught error, no message, no download"
    end
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| None | - | The export reads only in-memory React state loaded by other flows. No table, queue or external service is touched. |

## Authorization

- None in this flow. Each screen shows data fetched through tenant-scoped, authenticated endpoints owned by other flows (`forecast-view`, `forecast-performance`, `production-history`, `outage-management`, and `plant-portfolio` for the plant record); the CSV is a client-side copy of what the user may already see.
- No server-side check or audit entry exists for the export itself.
- Every export is an explicit column list in `lib/exports.ts`: response metadata, provenance, snapshot ids and provider data are not exported.

## Failure paths

| Condition | Result |
| --- | --- |
| Forecast, performance, production, or outages loading, or its first load failed | Button not rendered; a status line or error notice shows instead |
| A later refresh of the same query fails | Previous data kept with a "Could not refresh" alert; the button stays and exports that data |
| No issued forecast or stored estimate for the day | Forecast panel shows the empty state with no button |
| A list reloads after a save or a stale edit (outages), a save (production) | Button disabled and labelled "Working…" until the reload ends |
| No rows | Header line only, no fabricated row |
| No listed hours in the Comparison answer | Hourly download is hidden |
| Exception in a builder, `csvDocument` or Blob creation | Uncaught error in the synchronous click handler: no message, no file |
| The dates and kind leave no room for the plant in the 150 characters | `plantFilename` throws (uncaught, no file) instead of cutting the kind |

## Rules and invariants

- Forecast exports the figure shown on the day view. Comparison exports the issued figures that its read scores.

- Each builder lists its columns once (`table` in `lib/exports.ts`), one row per record. Header names are the screens' column names with their unit, in the language of the screen at download (`CsvFile.columns`); yes/no cells read Yes / No (Evet / Hayır); states and kinds use the screen labels. Numbers keep a dot and no unit; times are `plantTimestamp` values, ISO 8601 with a UTC offset, on the plant's wall clock except the hourly Comparison file, which uses the answer's production time zone. No file has `plant_id`, an id column or a `timezone` column; every file but production starts with "Plant"; only the technical details file has "Time zone".
- File names come from `plantFilename`: `pyracast-{plant-slug}-{dates}-{kind}.csv`, an ASCII slug of the plant name (`plant` when it has no ASCII letter or digit) shortened so the dates and kind stay within the 150 characters before `.csv`. A forecast file adds the shown issue's update time after the day on the plant's wall clock in ISO basic form (`{date}-20261110T1700-{kind}`). Automatic, Best forecast and a chosen time name different files when they show different updates. `ForecastPerformance.file` supplies `comparison` / `karsilastirma` and `ForecastPerformance.hourly_file` supplies `hourly-comparison` / `saatlik-karsilastirma`. The other English / Turkish kinds come from `CsvFile.files`: `generation` / `uretim`, `actual-production` / `gerceklesen-uretim`, `outages` / `kesintiler`, `technical-details` / `teknik-bilgiler`.
- Numbers are written bare (`fileNumber` in `lib/format`, `String(value)`), so precision and negative values survive; a non-finite number is empty. `null` becomes an empty unquoted cell. Strings are always double-quoted with doubled inner quotes.
- Formula neutralisation applies only to text. Leading apostrophes are set aside first; if the first character of the rest after any white space, control or format characters is `=`, `+`, `-` or `@` and the rest is not a plain signed number such as `-1.5`, the cell gets a leading apostrophe (`'+meter` is written `''+meter`). So the import removes exactly the one the download added (`unguarded`).
- The file starts with a UTF-8 BOM, uses CRLF line ends and ends with CRLF. The object URL is revoked after one second.
- Forecast CSV uses the full list of loaded intervals and omits synthetic `missing_source_interval` gap rows. The columns are Plant, Start, End, Forecast (MWh), and Average power (MW). For a forecast with an outage scenario, its value columns are Without outage (MWh), With outage (MWh), Average power without outage (MW), and Average power with outage (MW).
- A CSV for an estimate calculated afterwards contains Plant, Start, End, Estimate calculated afterwards (MWh), and Average power (MW). The Turkish energy header is “Sonradan hesaplanan tahmin (MWh).” The file contains every interval at the read's resolution. The name is `pyracast-{plant}-{date}-estimate-calculated-afterwards.csv` in English and `pyracast-{plant}-{date}-sonradan-hesaplanan-uretim-tahmini.csv` in Turkish.
- Production CSV has one row per interval with an effective value (`history.intervals`, not the cropped table): Start, End, "Actual (MWh)", Status, Source; it is the import format. Status is the saved status with the screen's label (the entered value's own status, a provider value's own status from `provider_originals[].quality`, "Different statuses" for an hour whose half hours differ): a row saved as Normal reads Normal also while a recorded outage covers it, although the screen shows the outage's status. Source is the saved source text of an entered value and the provider kind's label (UEVM, Real-time (EPİAŞ)) of a provider value.
- Daily Comparison CSV has one row per requested day. The columns are Plant, Date, Status, Reason, Actual (MWh), Forecast (MWh), Forecast time, Forecast − actual (MWh), and Provisional production. Forecast time is the scored `issue.slot_at` on the plant's clock for a matched issued day and is empty otherwise. Reason is filled for a day that was not compared.
- Hourly Comparison CSV has one row per listed hour across the range, in the answer's order. The columns are Plant, Start, End, Actual (MWh), Forecast (MWh), Forecast − actual (MWh), Forecast time, and Provisional production. Start, End and Forecast time all use the answer's production time zone (`performance.timezone`), so the three timestamps share one clock and carry their UTC offsets. Missing figures have empty cells, and Provisional production is empty when the actual is missing. The kind is `hourly-comparison` / `saatlik-karsilastirma`.
- When the Forecast screen labels a closest pick, the filename adds `closest-to-actual-of-recent-forecasts` or `son-tahminlerden-gercege-en-yakin` in Automatic and `closest-to-actual-of-all-forecasts` or `tum-tahminlerden-gercege-en-yakin` in Best. Comparison adds `automatic` or `otomatik` after the end date in Automatic. A chosen time adds a clock suffix such as `T0850`.
- Outages, one row per outage including cancelled ones: Plant, Title, Type, Status, Start, End, the three capacities still in service (MW), Notes.
- Technical details: Plant, "Latitude (°)", "Longitude (°)", Time zone, "Panel capacity (MWp)", "Inverter capacity (MW AC)", "Grid export limit (MW)", Meter point, Mounting, "Panel tilt (°)", "Panel azimuth (°)"; no revision.

## Tests

- `web/tests/csv.spec.ts`: encoder (BOM, CRLF, quoting, empty missing values, formula characters with plain signed numbers kept, non-finite numbers, header-only output).
- `web/tests/exports.spec.ts`: the whole header row of every file in both languages with a data row, the plant file name helper (shortened plant, refused kind), published forecast filenames and rows, the production round trip in both languages, the technical details file (not through its button), empty list gives the header only.
- Playwright downloads: `web/tests/workspace.spec.ts` (full safe forecast CSV, performance CSV hidden while loading and its content), `forecast-coverage.spec.ts` (outage scenario CSV and one update-time data line), `forecast-intervals.spec.ts` (forecast columns, both scenarios), `outages.spec.ts` (both scenarios, the outage export waits for the reloaded list), `epias-production.spec.ts` and `production-export.spec.ts` (production CSV, hidden or disabled while the day reloads, header-only empty day). `web/tests/exports.spec.ts` downloads both Comparison CSVs using the English and Turkish button labels.
- Gaps: no test of the technical details CSV button, exception handling or very large exports.
