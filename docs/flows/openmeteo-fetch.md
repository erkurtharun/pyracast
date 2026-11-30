# Fetch hourly Open-Meteo inputs

`pyracast.openmeteo.fetch` accepts one of ICON Global, ECMWF IFS 0.25°, ECMWF AIFS Single 0.25°
or GFS Global, a geographic point and an increasing whole-hour UTC window. The caller supplies
the clock used to timestamp request records. The client has no schedule or storage, and the
operator command is its current entry point.

| Function | Query |
| --- | --- |
| `fetch_newest` | Read each domain's run metadata, fetch the exact window, then read metadata again. Retain the observed initialization and availability times. Use `known` when both initialization times agree, `changed` when they differ, and `unknown` when either is absent. GFS has two domains. |
| `fetch_by_lead` | Query Previous Runs for a lead of 1–7 days and strip the lead suffix from returned variable names. |
| `fetch_run` | Query Single Runs by UTC initialization. The endpoint accepts `forecast_hours` starting at initialization. Validate every requested stamp through the last stamp, then retain the window. |

The Forecast and Previous Runs requests use inclusive provider stamps, from the first asked
hour's end to the window end. The result labels all rows by hour start. The request uses GMT,
ISO 8601, wind in m/s and land-cell selection, with the provider's default terrain downscaling.
See [Open-Meteo inputs](../IRRADIANCE.md#open-meteo-inputs) for the fields, units, and missingness.

## Mode and request record

`configured_access()` selects paid mode on the customer hosts when
`PYRACAST_OPENMETEO_API_KEY` is set. With `DEBUG` enabled, an empty key selects the public hosts.
With `DEBUG` disabled, an empty key raises `paid_mode_required` before any request. The operator
provisions the optional runtime setting through [secret provisioning](secret-provisioning.md).
Deployment does not run a weather fetch or require the key at startup.

Each result and each request record carries the mode. A record identifies the endpoint, host,
path, query without credentials, request time and call weight. A weather request uses ten
variables and at most 336 provider hours, including the prefix of a named run. The client
refuses a heavier request so callers can decide how to split work. Each metadata read is
recorded as one call. Fetching the newest data for all four models records 14 calls.

## Failures and key handling

Each GET makes one attempt and refuses redirects. The client uses the shared transport timeouts
and bounds each response to 2 MiB and a 30-second body deadline. Transport and deadline failures
are retryable. HTTP retryability follows `provider_retry`, including `Retry-After` on 429 and
503. HTTP 401 and 403 report access denied. Other permanent status failures report refusal,
and HTTP 400 can include up to 300 printable characters of provider reason. Malformed answers,
unexpected timestamps or units, invalid numbers, oversized bodies and echoed keys are refused.

The paid key is added only to the outgoing query. HTTPX and HTTPCore log records are scrubbed
while the request is active. A key found in the response headers, body or decoded JSON causes
the client to discard the response. Raised errors contain classified fields without the
underlying transport exception or request URL.

## Operator command

```sh
uv run --locked python scripts/openmeteo_fetch.py --model icon_global --point 39.0,35.0 --start 2026-11-30T12:00Z --end 2026-12-01T12:00Z
```

Use a current window for newest data. Add `--lead N` for a fixed lead or `--run ISO` for a named
run. The command prints JSON with mode, requests, run observations, grid cell, hour count,
missing cells and per-variable minima and maxima. It exits 0 for complete data, 1 for incomplete
data and 2 for a refusal or invalid arguments. It writes no files.

The `tests/test_openmeteo_*.py` tests replay recorded public responses on both host sets and
cover input validation, request bounds, schema and missingness, run observations, errors and
key handling. The operator command can also make a public request from a development checkout.
