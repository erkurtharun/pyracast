# Shadow forecasts at plant update times

Enrolled plants use their existing collection schedule to compute and retain forecasts for the
next two local days. The worker records one immutable result or failure per version, slot and
target day. Generation, saved days and Comparison use the series published for each date.
Forecast emails use Solcast until a method series is published for a day.

## Entry points

- The dispatcher runs `method` immediately after `collection`. The shared worker consumes
  `issue_method_forecast` messages from the `method` queue.
- `pyracast set_method_facts --username USER --plant-id ID --altitude-m METRES --history-from YYYY-MM-DD --facts YYYY-MM-DD:DC_MW:EXPORT_MW --reason REASON`
  records a new revision. Repeat `--facts` for later capacity changes. The first declaration
  covers the first history day, and both capacities are positive and finite. The history starts
  on or before the plant's local date when the facts are recorded.
- `pyracast forecast_method_status --username USER --plant-id ID [--slots N]` prints the latest
  revision and recent jobs. It lists each job's live issues with their origin, status, members,
  runs, energy and compute time.
  It also prints the effective series for the next three local dates starting today and the
  publication history, newest record first.
  `--export-inputs SLOT_ISO` exports canonical input JSON and reports whether its digests match
  the recorded live issue. Write these exports to the private analysis directory.
  `--retrospective trial|stored --from YYYY-MM-DD --to YYYY-MM-DD` inspects
  [retrospective values](retrospective-values.md) without writing to the database.
- `pyracast publish_forecast_series --username USER --plant-id ID --series SERIES --reason REASON [--now]`
  records the publication and prints the new row and the previous series on its first day.

## Sequence

```mermaid
sequenceDiagram
    participant D as Dispatcher
    participant P as PostgreSQL
    participant W as Worker
    participant O as Open-Meteo
    D->>P: Schedule latest enrolled slot after collection
    D->>W: Publish ready job when Solcast has gone first
    W->>P: Claim the job and select dated facts
    W->>O: Fetch missing gate runs and recent history
    W->>P: Store weather and read meter and outages at the slot
    W->>W: Compute registered versions for both days
    W->>P: Verify lease and commit all issues with job status
```

## Data

| Table | Use |
| --- | --- |
| `plants_plantmethodfacts` | Immutable altitude, history start and dated capacities, with operator and reason |
| `method_forecasts_methodslotjob` | Unique plant and slot, lease, attempts and retry time |
| `hosted_weather_hostedrun` | Credential-free runs, keyed by point, model, run and mode |
| `plants_methodissue` | Unique plant, version, slot and target day. Stores status, input digests, target run ids and SHA-256 digests, and issued figures with frozen outage scenarios. Origin is `live` or `retrospective`. A retrospective row requires `issued` status and a calculation time at or after its day's cutoff. |
| `plants_publishedseries` | Append-only effective local dates, series, recording times, actors and reasons |

## Authorization

An active platform administrator is required for all three commands. Dispatch and delivery use the
application database role. Collection eligibility and enrollment control scheduling, and the
worker locks the tenant, region, plant and job before claiming or writing an issue.

## Publication

- `published_series` and `published_series_by_day` resolve each plant's series from the newest
  applicable record by recording time and then id. A record applies on and after its first
  local date. Dates without a record use `solcast`. The range accessor uses one query.
- The first day is at least tomorrow and comes after the latest tomorrow shown in a prepared
  reminder. The command uses the reminder's saved preparation timestamp even after retention
  clears its rendered message. The tenant, region and plant are locked while the command checks
  the operator, reminders and issues and writes the record.
- Publishing a method series requires eligible paid issues for both local days after one of the
  two latest slots. Selecting the series already in force from the first day onward is refused. Use
  `--series solcast --now` for a rollback effective today. Earlier dates retain the previously
  recorded series. The command exits with 1 on refusal and 2 for invalid arguments, missing
  authority or a busy plant.
- `plants/issued_forecasts.py` selects published method days and their newest paid live issue known at
  the read time and issued strictly before the day's cutoff. An optional slot bound supports
  reading at a scheduled send. A failed or free issue leaves older eligible issues available.
  A method day with zero eligible issues carries an empty result for that series. An issue is
  stale when its age exceeds 24 hours at the earlier of the read time and the cutoff.
- `retrospective_days` returns the paid retrospective issue with the latest update time for each
  past local day in the requested range. It has no caller yet.
- Generation, the days response and Comparison use the shared selector. The days response
  supplies the saved offline figures. Generation, its CSV filename and the saved page use
  the issue's update time. Calibration status uses the range accessor for the current local
  day, which decides whether the plant offers the Calibration tab.
- The forecast email reads each day's published series. On method days it caps issue selection at
  the send slot and the preparation deadline, and uses the issue's saved 60-minute figures. The
  delivery stores the issue selected for tomorrow. See [reminder delivery](reminder-delivery.md).

## Failure paths

| Condition | Result |
| --- | --- |
| No configuration at the slot, unsupported mounting or incomplete facts | Both days record `no_configuration`, `unsupported_mounting` or `facts_incomplete` |
| Refused run or missing daylight data | Try an earlier cycle within the target floor. History can use the fixed 24-hour archive. |
| Other provider error | Retry with provider backoff. The fifth attempt computes from held inputs with recorded error codes. |
| Request or compute budget reached | Defer and reuse stored runs. The fifth attempt records `attempts_exhausted`. |
| Insufficient inputs or a method calculation error | Keep `too_few_members`, `short_meter_history`, `short_analog_history`, `missing_hours` or `method_error` without figures. Other versions can still issue. |
| Lost lease | The worker leaves the issue tables untouched. |

## Rules and invariants

- The newest eligible slot follows the plant's collection times, bounded by the first facts
  revision. Earlier waiting jobs become stale. A same-slot pending or running Solcast forecast
  takes priority.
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
  can remain missing in the inputs. History uses the D+1 gate relation, then the 00:00 UTC
  D−2 fallback and the fixed 24-hour archive. Both targets share the same first day of history.
- Meter and outage evidence are bounded by the slot. A newer configuration's row replaces any
  overlapping older hour, regardless of quality. Only valid whole hours reach the method.
  Weather is bounded by the end of the fetch step and restricted to the recorded provider mode.
  Replay uses the weather and meter acquisitions visible to the issue. Free-mode issues are local
  to development.
- A request must start before 100 s and reading and computing must start before 90 s. The
  actor limit is 210 s and the lease is 300 s. A slot uses at most five attempts.
- Issued figures are stored at 30 and 60 minutes with the export limit in effect on the target
  date. The figures and frozen outage scenarios use the same local day and daylight at the
  plant's region point. The scenario uses the median steps already capped at the export limit.
  A DC derating scales the capped power and can give a slightly low result near the export limit.

## Tests

The `tests/test_method_*.py` files pin the gate, history and meter vintage, payloads, retries,
leases, commands and customer read isolation. `tests/test_published_series.py`,
`tests/test_publish_command.py` and `tests/test_issued_forecasts.py` cover publication precedence,
rollback, reminder and cutoff boundaries, and snapshot isolation. The PostgreSQL schema and
purge tests cover immutability, same-plant references and deletion order.
`tests/test_retrospective_issues.py` covers origin constraints, issue selection, operator status
and unchanged customer reads.
