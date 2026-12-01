# Store hosted weather and load its history

Platform operators load Open-Meteo history for an active plant from the application shell.

## Entry points

- `pyracast load_weather_history --plant ID --from YYYY-MM-DD --until YYYY-MM-DDTHH:00Z [--dry-run] [--max-calls N]`.
- `pyracast.hosted_weather.history.load_history` plans, fetches and reports a load.
  `store_series` validates and writes one fetched series.
- The [shadow forecast worker](method-issues.md) uses the same store for target runs and recent
  history refills. It selects rows from its access mode at the rounded plant point.

## Sequence

```mermaid
sequenceDiagram
    actor O as Operator
    participant C as load_weather_history
    participant P as History plan
    participant M as Open-Meteo client
    participant DB as PostgreSQL
    O->>C: "Run with plant ID and date range"
    C->>DB: "Read the active plant and its region"
    C->>C: "Validate dates and select access mode"
    C->>P: "Plan keys for the date range and time zone"
    P-->>C: "Planned items"
    C->>DB: "Read held keys for the point and mode"
    DB-->>C: "Held keys"
    C->>C: "Drop held keys from the plan"
    alt Dry run
        C->>C: "Return pending and held counts"
    else Load
        C->>C: "Check pending count against the call budget"
        alt Budget exceeded
            C->>C: "Record the stop code"
        else Within budget
            loop Each pending item until stopped
                C->>M: "Fetch the series outside a transaction"
                alt Series returned
                    M-->>C: "Hourly values"
                    C->>DB: "Insert the row in one short transaction"
                else HTTP 400 refusal
                    M-->>C: "Refusal"
                    C->>C: "List the refusal and continue"
                end
            end
        end
    end
    C-->>O: "Write the JSON report to stdout"
```

1. `--from` is a local date. `--until` is a whole UTC hour from local midnight through the
   current hour. A runtime key selects paid mode. With `DEBUG` and an empty key, the mode is free.
2. Fixed 24- and 48-hour leads cover all four models from the UTC day containing local
   midnight of `--from` through 2026-04-04.
3. Named runs start two days before `--from`, with a floor of 2026-04-02 UTC. Through `--until`,
   the plan includes all four models at 00:00 UTC and the two ECMWF models at 18:00 UTC.
4. The command prints progress to stderr every 100 processed items. The JSON report includes
   mode, plant ID, pending total and counts by model and kind, held and stored counts, calls,
   refusals and the stop code or null.

## Data

`hosted_weather_hostedrun` stores 72 hours from a named initialization or 24 hours from a
fixed lead at UTC midnight. Each row contains five hourly arrays, grid-cell and elevation
provenance, request metadata without credentials, fetch time and a SHA-256 over the key and
weather values. See
[Open-Meteo inputs](../IRRADIANCE.md#open-meteo-inputs) for units and time labels.

## Authorization

Platform operators with access to the production application shell can run the command. Rows
belong to the platform and carry no plant or tenant ID. Customer forecasts still use the
existing collection flow.

## Failure paths

- Missing or malformed production credentials, denied access, invalid arguments and an
  exceeded call budget exit 2. The release also checks the runtime credential before startup.
- Open-Meteo HTTP 400 refusals are listed with the model, kind, first hour and safe reason.
  Processing continues. An unrecognised HTTP 400 stops the load with exit 1.
- Transient failures get up to three attempts using the shared retry delay and the remaining
  call budget. A third transient failure or a schema, size or unsafe response error stops the
  load with exit 1. A rerun starts with the keys still missing.
- A database failure exits 1 with `storage_failed`. Earlier inserts remain committed.
- PostgreSQL also enforces array dimensions and lengths, point bounds, request credential
  exclusion and UTC run cycles.

## Load after release

Run the command in the API container with `--from 2025-11-01` and the latest eligible 18:00 UTC
initialization as `--until`. Confirm the pending count with `--dry-run`, then run the load.
Repeat the command to confirm held rows and zero requests for the available history. Provider
refusals remain eligible for a later attempt.

## Rules and invariants

- The natural key is point, model, kind, first hour and mode. A paid load only uses paid rows.
- The point is the region location rounded to 0.01 degree. Plants in the same cell share
  history. A move within the cell keeps that history. A move out of it needs a new load.
  The old rows stay.
- Fetches run outside a database transaction. Each row is committed in its own short
  transaction. A concurrent insert of the same key counts as held. Concurrent loads can
  spend duplicate requests.
- PostgreSQL rejects updates and deletes of stored rows.
- Values the provider did not give are stored as nulls.
- The load continues when the provider returns a finite value outside a field's physical range.
- Every wire request counts against `--max-calls`, including retries. The default is 3,000.

## Tests

The hosted-weather tests replay published answers at a neutral point. They exercise paid and
free access, stored values and provenance, request limits, moves, resumption, secrecy and
PostgreSQL uniqueness and immutability. The deployment check and runtime secret tests cover
the release gates.
