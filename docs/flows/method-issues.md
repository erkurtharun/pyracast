# Issue forecasts at plant update times

Enrolled plants use their forecast update schedule to compute forecasts for the slot's own
local day and the next two local days. The worker records one immutable result or failure per
version, slot and target day. Forecast, saved days and Comparison select from eligible live issues for
every plant. Forecast emails read the newest eligible live issue for each day.

## Entry points

- The dispatcher runs `method` first, before notifications and provider collection. The shared worker consumes
  `issue_method_forecast` messages from the `method` queue.
- `pyracast set_method_facts --username USER --plant-id ID --altitude-m METRES --history-from YYYY-MM-DD --facts YYYY-MM-DD:DC_MW:EXPORT_MW --reason REASON`
  records a new revision. Repeat `--facts` for later capacity changes. The first declaration
  covers the first history day, and both capacities are positive and finite. The history starts
  on or before the plant's local date when the facts are recorded.
- `pyracast forecast_method_status --username USER --plant-id ID [--slots N]` prints the latest
  revision and recent jobs. It lists three live issues per version for a completed slot with
  their origin, status, members, runs, energy and compute time.
  `--export-inputs SLOT_ISO` exports one entry per recorded computation call, ordered by the
  first target day. Each entry contains the target days, canonical input JSON and whether its
  digests match the recorded issues. The export also reports whether every call matches.
  Write these exports to the private analysis directory.
- See [Past-day forecast calculations](retrospective-values.md) for the console and command.

## Sequence

```mermaid
sequenceDiagram
    participant D as Dispatcher
    participant P as PostgreSQL
    participant W as Worker
    participant O as Open-Meteo
    D->>P: Schedule latest eligible slot
    D->>W: Publish ready job
    W->>P: Recheck the update clock, claim and select dated facts
    W->>O: Fetch missing and eligible partial runs for target days and recent history
    W->>P: Store weather and read meter and outages at the slot
    W->>W: Compute the next two days
    W->>P: Verify lease and commit day-ahead issues while the job runs
    W->>O: Fetch runs still needed for the slot's own day
    W->>W: Compute the slot's day in a separate call
    W->>P: Verify lease and commit the same-day issue with the final job status
```

## Data

| Table | Use |
| --- | --- |
| `plants_plantmethodfacts` | Immutable altitude, history start and dated capacities, with operator and reason |
| `method_forecasts_methodslotjob` | Unique plant and slot, lease, attempts and retry time |
| `hosted_weather_hostedrun` | Immutable, credential-free weather acquisitions keyed by point, model, kind, first hour, mode and version |
| `plants_methodissue` | Unique plant, version, slot and target day. Stores status, input digests, target run ids and SHA-256 digests, and issued figures with frozen outage scenarios. Origin is `live` or `retrospective`. A retrospective row requires `issued` status and a calculation time at or after its day's cutoff. |
| `plants_publishedseries` | Append-only effective local dates, series, recording times, actors and reasons |

## Authorization

An active platform administrator is required for both commands. Dispatch and delivery use the
application database role. Scheduling requires an enrolled plant with an active region approved
at its current revision and updates enabled. The worker locks the tenant, region, plant and job
before claiming or writing an issue.

## Customer reads

- `plants_publishedseries` retains its historical rows without an application reader.
- `plants.issue_choice.chosen_days` reads paid live options for every requested day through
  `issue_options` in one statement. Issues must be known at read
  time and, for a past day, issued strictly before its stored cutoff. Options are newest slot
  first. The chosen issues are loaded together after selection. A day with no eligible method issue carries an empty result. The forecast for today and later days is stale when more than one
  day and fifteen minutes have elapsed since issuance.
- `retrospective_days` returns the paid retrospective issue with the latest update time for each
  past local day in the requested range. It has no caller yet.
- Generation, the days response and Comparison use the shared selector. The days response
  supplies the saved offline figures. Generation, its CSV filename and the saved page use
  the issue's update time. Stored `ForecastIssuance` rows have no customer forecast reader.
- The forecast email uses `issued_days` to select both days.
  It bounds the update by the send slot and the issue time by the preparation deadline and
  uses the issue's saved 60-minute figures. The bounded wait includes the same-day calculation
  while the job holds its lease. If today's update fails, the email uses the newest earlier
  eligible issue for today. The delivery stores tomorrow's selected issue.
  See [reminder delivery](reminder-delivery.md).

## Failure paths

| Condition | Result |
| --- | --- |
| An update time was removed or the schedule now takes effect after the job's slot | The worker marks the job `stale` with `schedule_changed` before taking an attempt. |
| No configuration at the slot, unsupported mounting or incomplete facts | All three days record `no_configuration`, `unsupported_mounting` or `facts_incomplete`. |
| Weather data key refused (401 or 403) | Stop further requests for this update and compute the remaining work from held weather. A day-ahead refusal also governs the same-day stage, including a resumed delivery. The next update can request weather again, and the console flags the refusal at the latest live update. |
| Refused run (400) or missing daylight data | Try an earlier cycle within the target floor. Try an eligible partial run once first. A failed recovery request records its outcome and the walk continues. History can use the fixed 24-hour archive. |
| Other provider error during an initial day-ahead request | Retry with provider backoff. Rate limits and temporary outages can set `Retry-After`. The fifth attempt can compute from held inputs with recorded error codes. |
| Request or compute budget reached during day-ahead work | Defer and reuse stored runs. On the fifth attempt all three days record `attempts_exhausted`. |
| Day-ahead input preparation raises a validation error | All three days record `method_error`. |
| Every version fails the day-ahead call | All three days record `method_error` and no same-day call runs. |
| Same-day provider error or budget exhausted | A non-refusal error on a required request or an exhausted stage budget records `attempts_exhausted` for the slot's own day. The job succeeds with its saved day-ahead rows. |
| Same-day input or calculation error | The slot's own day records `method_error`. The job succeeds with its saved day-ahead rows. |
| Insufficient inputs or a method calculation error | Keep `too_few_members`, `short_meter_history`, `short_analog_history`, `missing_hours` or `method_error` without figures. Other versions can still issue. |
| Lost lease | A new claim with saved day-ahead issues completes only the slot's own day with their recorded site and provider outcomes, or records `attempts_exhausted` for it at the attempt limit. Without saved issues the slot runs again, or all three days record `attempts_exhausted` at the attempt limit. |

Same-day failure rows written without a prepared input manifest carry only
`provider_outcomes` in their inputs on every delivery path.

## Rules and invariants

- `update_timing` uses every saved time or the default local clock. The slot must be at or after
  the original approval slot, the schedule's effective time and the first facts revision.
  Earlier waiting jobs become stale when a new slot is scheduled.
- A pending job or one running under a live lease defers provider forecast and paired actuals
  publication for the same region and slot. Provider account state and quota affect only provider
  collection.
- The newest cycle whose inferred publication time is at or before the slot is tried first.
  This gate run is tried even if it predates 00:00 UTC two days before the target. The provider's
  response determines whether the run is usable. Fallbacks go from newest to oldest and stop at
  that 00:00 UTC floor.

  | Member | UTC cycles | Publication lag |
  | --- | --- | --- |
  | ICON Global | 00:00 | 5 h |
  | GFS | 00:00 | 5 h 30 min |
  | AIFS 0.25° | 00:00, 18:00 | 6 h 30 min |
  | IFS 0.25° | 18:00 | 8 h |

- A named run needs GHI, DNI, DHI and air temperature for every daylight hour. Night gaps
  can remain missing in the inputs. The permanent leading radiation gaps are three stored
  hours for AIFS, one for IFS and zero for ICON and GFS. An unmet daylight hour beyond the
  leading gap and inside the 72-hour window makes the newest held acquisition eligible for one
  recovery request per run per delivery when it was fetched before the slot and less than 24 hours
  after initialization. A successful response is appended as the next version even if its values
  match. If a version advances, the stage checks the same days again against the newest versions
  and can fetch earlier cycles.
  History uses the D+1 gate relation, then the 00:00 UTC
  D−2 fallback and the fixed 24-hour archive. The day-ahead call includes history through
  the slot day. The same-day call uses the same lead relation and ends history the day before
  the slot.
- Meter and outage evidence are bounded by the slot. A newer configuration's row replaces any
  overlapping older hour, regardless of quality. Only valid whole hours reach the method.
  New work reads each run's highest version fetched by the end of the fetch step in the recorded
  provider mode. Replay uses the exact weather row IDs and meter acquisitions recorded with the
  issue. Free-mode issues are local to development.
- A required request must start before 100 s. A recovery request must start before 40 s to
  reserve 50 s for the provider response before the 90 s compute start limit. After the recovery
  cutoff the job keeps the held version and records `compute_budget`. Same-day work and each
  input preparation must start before 90 s. The actor limit is 210 s and the lease is 300 s.
  A slot uses at most five attempts.
- Issued figures are stored at 30 and 60 minutes with the export limit in effect on the target
  date. The figures and frozen outage scenarios span the whole local day, including 23- and
  25-hour days, using daylight at the plant's region point. The scenario uses the median steps
  already capped at the export limit.
  A DC derating scales the capped power and can give a slightly low result near the export limit.

## Tests

The `tests/test_method_*.py` files pin the gate, history and meter vintage, payloads, retries,
leases, commands and customer read isolation. `tests/test_published_series.py` covers registered
series names, immutability, the known-series constraint and the absence of application writers.
`tests/test_method_reads_unchanged.py` checks that application code has no readers for the rows.
`tests/test_issued_forecasts.py` covers issue eligibility and the cutoff rules for customer reads
and email. The PostgreSQL schema and purge tests cover immutability, same-plant references and
deletion order.
`tests/test_retrospective_issues.py` covers origin constraints, issue selection, operator status
and unchanged customer reads.
`tests/test_method_same_day.py`, `tests/test_method_email_same_day.py` and
`tests/test_same_day_reads.py` cover isolated commits, fallback and the latest eligible issue
in forecast emails and customer reads.
