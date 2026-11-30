# Store hosted weather and load its history

Platform operators load Open-Meteo history for an active plant from the application shell. The
archive is shared by plants whose region coordinates round to the same hundredth of a degree.

## Entry points

- `pyracast load_weather_history --plant ID --from YYYY-MM-DD --until YYYY-MM-DDTHH:00Z [--dry-run] [--max-calls N]`.
- `pyracast.hosted_weather.history.load_history` plans, fetches and reports a load.
  `store_series` validates one fetched series and writes one immutable row.

## Sequence

1. The command resolves the active plant, its region and time zone. It interprets `--from` as
   a local date and accepts a whole UTC hour for `--until` from local midnight through the
   current hour. The runtime key selects the paid hosts. Development with an empty key uses
   the public hosts and records free mode.
2. From the UTC date containing the local midnight of `--from` through 2026-04-04, the plan
   includes fixed 24- and 48-hour leads for all four models in whole UTC days. From two days
   before `--from`, with a floor of 2026-04-02 00:00 UTC, through `--until`, the plan includes
   00:00 UTC runs for all four models and 18:00 UTC runs for the two ECMWF models.
3. The loader removes keys already held at the rounded point in the selected mode. A dry run
   returns the pending plan and held counts. A load checks the pending count against
   `--max-calls` (default 3,000). Each wire request, including retries, uses one call.
4. The loader fetches each pending series outside a database transaction and commits each
   successful insert in a short transaction. A concurrent insert of the same key counts as
   held. Concurrent loaders can spend duplicate requests.
5. Every 100 processed items the command prints counts to stderr. It writes one JSON report
   to stdout with mode, plant ID, planned count, plan counts by model and kind, held and stored
   counts, calls, the list of refusals, and the stop code or null.

## Data

`hosted_weather_hostedrun` stores 72 hours from a named initialization or 24 hours from a
fixed lead at UTC midnight. The key consists of point, model, kind, first hour and mode. Each
row contains five nullable-value arrays, grid-cell and elevation provenance, request metadata
without credentials, fetch time and a SHA-256 over the key and weather values. See
[Open-Meteo inputs](../IRRADIANCE.md#open-meteo-inputs) for units and time labels.

A location change within the rounded cell keeps the same history. After a move to a different
cell, the operator runs the load again for the new cell. The old weather rows remain immutable.

## Authorization

Platform operators with access to the production application shell can run the command. Rows
belong to the platform and carry no plant or tenant ID. Customer forecasts still use the
existing collection flow.

## Failure paths

- Missing or malformed production credentials, denied access, invalid arguments and an
  exceeded call budget exit 2. The release also checks the runtime credential before startup.
- HTTP 400 refusals are listed with the model, first hour and safe reason. Processing continues.
  Structurally valid series with nulls are stored with those nulls.
- Transient failures get up to three attempts using the shared retry delay and the remaining
  call budget. A third transient failure or a schema, size or unsafe response error stops the
  load with exit 1. A rerun starts with the keys still missing.
- A database failure exits 1 with `storage_failed`. Earlier inserts remain committed.
- PostgreSQL rejects changes to stored rows and enforces the natural key, array dimensions
  and lengths, point bounds, request credential exclusion and UTC run cycles.

## Load after release

Run the command in the API container with `--from 2025-11-01` and the latest eligible 18:00 UTC
initialization as `--until`. Confirm the pending count with `--dry-run`, then run the load.
Repeat the command to confirm held rows and zero requests for the available history. Provider
refusals remain eligible for a later attempt.

## Tests

The hosted-weather tests replay published answers at a neutral point. They exercise paid and
free access, stored values and provenance, request limits, moves, resumption, secrecy and
PostgreSQL uniqueness and immutability. The deployment check and runtime secret tests cover
the release gates.
