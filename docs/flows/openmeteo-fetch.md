# Fetch hourly Open-Meteo inputs

`pyracast.openmeteo.fetch` accepts one of ICON Global, ECMWF IFS 0.25°, ECMWF AIFS Single 0.25°
or GFS Global, a geographic point and an increasing whole-hour UTC window. The caller supplies
the clock used to timestamp request records. The client has no schedule or storage.

## Entry points

The operator command is the current entry point.

```sh
uv run --locked python scripts/openmeteo_fetch.py --model icon_global --point 39.0,35.0 --start 2026-11-30T12:00Z --end 2026-12-01T12:00Z
```

Use a current window for newest data. The command calls `fetch_newest` by default. Add `--lead N`
for `fetch_by_lead` or `--run ISO` for `fetch_run`.

## Sequence

`configured_access()` selects paid mode on the customer hosts when
`PYRACAST_OPENMETEO_API_KEY` has a valid key. With `DEBUG` enabled, an empty key selects the public
hosts. Deployment starts without a weather fetch and the key is optional at startup.

| Function | Query |
| --- | --- |
| `fetch_newest` | Read each domain's run metadata, then fetch the exact window. If a required value is missing, return `IncompleteSeries` with the metadata and forecast requests made so far. For a complete forecast, read each domain's metadata again and retain the observed initialization and availability times. Use `known` when both initialization times agree, `changed` when they differ, and `unknown` when either is absent. GFS has two domains. |
| `fetch_by_lead` | Query Previous Runs for a lead of 1–7 days and strip the lead suffix from returned variable names. |
| `fetch_run` | Query Single Runs by UTC initialization. The endpoint accepts `forecast_hours` starting at initialization. Validate every requested stamp through the last stamp, then retain the window. |

The command prints JSON with mode, requests, run observations, grid cell, hour count, missing
cells and per-variable minima and maxima. It exits 0 for complete data and 1 for incomplete data.

## Data

The flow touches no database table and the operator command writes no files.

Each result and each request record carries the mode. A record identifies the endpoint, host,
path, query without credentials, request time and call weight. See [Open-Meteo inputs](../IRRADIANCE.md#open-meteo-inputs)
for the fields, units, and missingness.

## Authorization

The flow has no product role. The key is an operator-held platform secret. The operator
provisions the optional runtime setting through [secret provisioning](secret-provisioning.md).

## Failure paths

- A malformed key raises `invalid_api_key` in either mode. An empty production key raises
  `paid_mode_required`. Both errors are non-retryable and occur before any request.
- A named run initialized after the first requested hour raises `ValueError` before any request.
- Transport and deadline failures are retryable. HTTP retryability follows `provider_retry`,
  including `Retry-After` on 429 and 503. HTTP 401 and 403 report access denied. Other permanent
  status failures report refusal, and HTTP 400 can include up to 300 scrubbed printable
  characters of provider reason.
- Malformed answers, unexpected timestamps or units, invalid numbers, oversized bodies and
  echoed keys are refused. Raised errors contain classified fields without the underlying
  transport exception or request URL.
- The command exits 2 on a refusal or invalid arguments. On `OpenMeteoError`, stderr contains
  the code and, when present, the reason separated by one space.

## Rules and invariants

- After trimming surrounding whitespace, a non-empty key must use only RFC 3986 unreserved
  characters (`A-Z a-z 0-9 - . _ ~`). The client sends it only in the outgoing query, scrubs it
  from HTTPX and HTTPCore log records during the request and rejects echoes in response headers,
  redirect targets, the response body or decoded JSON.
- Each GET makes one attempt and refuses redirects. The client uses the shared transport
  timeouts and bounds each response to 2 MiB and a 30-second body deadline.
- Forecast and Previous Runs requests use inclusive provider stamps from the first requested
  hour's end to the window end. The result labels all rows by hour start. A named run must be
  initialized at or before the first requested hour.
- The request uses GMT, ISO 8601, wind in m/s and land-cell selection, with the provider's
  default terrain downscaling.
- A weather request uses ten variables and at most 336 provider hours, including the prefix
  of a named run. The client refuses a heavier request so callers can decide how to split work.
  Each metadata read is recorded as one call. A complete newest fetch for all four models
  records 14 calls.

## Tests

The `tests/test_openmeteo_*.py` tests replay recorded public responses on both host sets and
cover input validation, request bounds, schema and missingness, run observations, errors, key
handling, package purity and command output. The operator command can also make a public request
from a development checkout.
