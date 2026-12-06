# Load hosted weather history

Approving an eligible tracking plant lets the dispatcher load missing Open-Meteo history in quiet time.
The platform console shows an estimate beside Approve and tracks progress under Preparation.

## Planning

The plant must be active, tracking, approved at its current location revision and in a supported
time zone. Its current capacity list must cover a day on or after its declared production start.
The planning interval begins at the latest of the local day 365 days ago, the declared start, the
first day of the latest capacity list and the applicable method facts date.

Valid effective manual meter hours and current EPİAŞ jobs establish eligible days. A realtime job
covers its target date. A settlement job contributes every day of its period inside the planning
interval. Failed or superseded jobs do not qualify. An enabled connection with no covered day
shows Waiting for production data. The preview and dispatcher use the same paid-mode planner and
read stored evidence without contacting providers.

History includes fixed 24-hour leads through 4 April 2026 and named runs from 2 April 2026 onward.
It retains the two-day named-run lookback, skips gaps in eligible production coverage and
deduplicates overlapping keys. When the final covered day is within the two-day named-run lookback of the containing local day, the connected window includes the current ready runs. Older evidence only supplies keys serving its covered days. Named runs become eligible at their expected publication times.
ICON and GFS publish 5 hours and 5 hours 30 minutes after initialization. AIFS and IFS publish
6 hours 30 minutes and 8 hours after initialization. History uses all four midnight runs and both
18:00 UTC ECMWF runs. Fixed 48-hour acquisitions remain available in storage.

The dispatcher cancels stale open scopes independently of the creation planner. In quiet time it
checks one new candidate per cycle in rotating plant order. An unchanged no-work result can be
reused until the next publication, deferral deadline or local day. The open load keeps its rounded
point, approval revision, dates and exact planning time. Clock advances do not replace it. Date
changes that narrow the original scope can remove its pending keys. Later loads take on newly
eligible keys.

## Delivery

The shared background worker prefers recent history. Each delivery sends at most 20 requests at
least one second apart, newest first within the recent and older groups. Publication, claim and
each request honor live-work priority. Each attempt rechecks the lease, plant scope, purchase key
and held weather before it reserves one call against both the load and UTC-month limit. The reservation
commits before HTTP. Failed or interrupted attempts keep their reservations.

A named run may receive one partial recovery per load. The newest stored version is checked
against daylight, excluding the known leading gaps for AIFS and IFS. The scope's planning instant
stays fixed across retries. If another worker completes the same point and key first, the held
version avoids another request. The morning worker can use the same complete named runs.

A readable empty response or a reason-bearing 400 before publication age 24 hours defers that key.
The plant's future loads honor the same deadline. A mature readable empty response stops the load
and appears in the platform alarm. A settled reason-bearing named-run 400 establishes shared
absence only when another series was stored in the same delivery. Fixed leads do not establish
absence. Temporary failures delay the next attempt, and a rate limit can delay all history loads.
Access refusal stops all history until a platform administrator chooses Retry. The monthly cap,
per-load cap and access pause are independent of morning forecasts and market-provider work.

## Operator access and retention

The platform administrator can review the quote, preparation status, alarms and limits in the
console. Platform Settings starts at 2,500 calls per load and 10,000 per UTC month. The positive
whole-number load limit cannot exceed the month limit, which can be set to at most 1,000,000.
Retry retains committed spend. Trash fences an open load immediately. Hard purge removes the
plant's load records and keeps shared acquisitions, absences and monthly usage.

## Data

`hosted_weather_hostedrun` stores 72 hours from a named initialization or 24 hours from a
fixed lead at UTC midnight. Each acquisition has a version starting at one. A row contains five
hourly arrays, grid-cell and elevation provenance, request metadata without credentials, fetch
time and a SHA-256 over the key and weather values. See
[Open-Meteo inputs](../IRRADIANCE.md#open-meteo-inputs) for units and time labels.

## Storage and reuse

- The unique key is point, model, kind, first hour, mode and version. A paid load only uses paid
  rows. A fixed lead has version one.
- "Weather grid cell or height changed" compares stored runs for each active approved plant at its rounded point. For each access mode, model, kind and UTC cycle hour, it compares the latest stored version of a run with the latest stored version of the preceding run as of the check time. Each event stays visible for 14 days from the run's first UTC hour. The row names the model, the UTC run time and whether the grid cell changed or only the height changed. The review reads stored metadata and forecasts continue as before.
- The point is the region location rounded to 0.01 degree. Plants in the same cell share
  history. A move within the cell keeps that history. A move out of it needs a new load.
  The old rows stay.
- For a named run, the loader checks the newest acquisition for missing GHI, DNI, DHI or air
  temperature during daylight over the 72 hours at the rounded point and recorded elevation. It
  ignores the first three stored hours for AIFS and the first hour for IFS. A run is eligible for
  one recovery request per load if the newest version arrived before the load started and less
  than 24 hours after initialization. A successful fetch appends a version even if the values match
  the prior row.
- The morning forecast uses the newest version complete for each forecast day. Its four
  gate runs can be requested or refetched once per check, up to ten checks that day.
  Earlier runs and history come from storage.
- PostgreSQL rejects updates and deletes of stored rows.
- Values the provider did not give are stored as nulls.
- The load continues when the provider returns a finite value outside a field's physical range.
