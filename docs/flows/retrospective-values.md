# Past-day forecast calculations

Past-day calculations use the forecast method at the plant's scheduled update times on the
day before each target date. A successful calculation stores one retrospective issue for the
target day, with the actual calculation time. Live forecasts, publication and delivery continue
to use live issues.

## Entry points

- `start_retrospective` records a request from an active platform administrator and creates its
  units in one transaction. The caller supplies the facts revision it reviewed.
- `dispatch_retrospective` reserves a due unit during the dispatcher cycle. The
  `compute_retrospective_unit` actor calls `deliver_retrospective_unit` to claim and compute it.
- `retrospective_page` reads the available period, the latest unsettled update time, counts and
  refusal reasons, and up to ten recent requests. The caller provides a read snapshot.
- An active platform administrator can run
  `pyracast forecast_method_status --username USER --plant-id ID --retrospective trial --from YYYY-MM-DD --to YYYY-MM-DD`.
  Use `stored` to replay saved issues and verify input digests, or to read a finished unit's
  refusal. Each mode prints one canonical JSON line per day and update time, in that order.
  Repeat `--time HH:MM` to choose update times. By default the command uses every time in the
  current period. Trial uses the current time as its input vintage. Both modes are read-only.
  Stored output includes an entry with null status for an untouched slot.

## Sequence

```mermaid
sequenceDiagram
    actor A as Platform administrator
    participant R as Retrospective functions
    participant P as PostgreSQL
    participant D as Dispatcher
    participant C as Shared worker
    participant S as forecast_method_status
    A->>R: Start with the reviewed facts revision
    R->>P: Lock tenant, region and plant. Check facts, period, days and times.<br/>Save request and units in one transaction.
    D->>P: Reserve one due unit while quiet
    D-->>C: Send the unit id after commit
    C->>R: Deliver one unit
    R->>P: Take the publication lock, recheck live priority and clear the reservation when live work waits
    R->>P: When quiet, lock tenant, region, plant, unit and request in order and take a lease
    R->>P: Read stored weather, meter and outages as of request creation
    R->>R: Compute the target day using only stored inputs
    R->>P: Relock and verify the lease. Save one retrospective MethodIssue or a refusal.<br/>Finish the request with its last unit.
    A->>S: Run trial or stored
    S->>P: Validate slots and read inputs, saved issues or refusals in a read snapshot
    S->>S: Compute trial values or replay saved issues in the snapshot
```

## Data

| Table | Use |
| --- | --- |
| `method_forecasts_retrospectiverequest` | Plant, pinned facts, actor, dates, update times, creation vintage and completion. One open request per plant. |
| `method_forecasts_retrospectiveunit` | A target day and slot, dispatch reservation timestamp, lease, attempt count, outcome and refusal reason. |
| `plants_methodissue` | Immutable successful values and their recorded inputs, under the shared plant, version, slot and day key. |

## Authorization

Starting a request and running the command require an active platform administrator. The dispatcher
and worker pick up work from stored requests, and the platform administrator can see phase and queue
health in Operations. Customer screens, APIs and email only read live rows.

## Failure paths

| Condition | Result |
| --- | --- |
| Stale facts revision or a request already open at start | Refuse with a conflict. |
| No eligible period, dates outside it or a reversed range at start | Refuse with a date-out-of-range error. |
| Empty, duplicate or unscheduled update times, or more than 1,000 day and time combinations at start | Refuse with an invalid-request error. |
| Busy plant at start | Fail immediately on lock contention. |
| Missing or inactive plant at start | Refuse with a not-found error. |
| Existing issue holds the key | Complete the unit as `already_there`. |
| Calculation refuses a unit | Record the reason on the unit and leave the issue table untouched. |
| Transient failure | Allow up to three attempts, then complete the unit with `attempts_exhausted`. |
| Lease lost before completion | Leave data untouched. |
| Plant trashed, region not approved or request closed at claim or completion | Leave data untouched. |
| Live work becomes due or an update window opens before claim | Clear the reservation and leave the unit eligible without spending an attempt. |
| Publication fails or the unit is never claimed | The reservation expires and a quiet cycle can send the unit again. |
| Command run by a user without active platform administrator access, or plant missing or inactive | Exit with code 2. |
| Missing required dates, dates outside the period or reversed, invalid times, or too many combinations in the command | Exit with code 2. |
| Retrospective mode combined with input export, or date or time options used without retrospective mode | Exit with code 2. |
| Trial has no method facts | Exit with code 2. |

## Rules and invariants

- The plant needs a current tracking configuration, collection eligibility and at least one
  scheduled update time. The period starts on the later of 2026-04-04 and 60 days after the
  recorded history start. It ends by yesterday, before the first live issued target day.
  Every scheduled slot for an eligible day must be strictly before the first live method job,
  or before the latest facts revision if no job exists.
- Requests store update times in ascending order and allow up to 1,000 day and time
  combinations. A local time skipped by a clock change creates no unit.
- The request creation time bounds stored weather acquisitions and meter and outage evidence.
  Target weather uses the same gate runs and fallbacks as a live issue, with the usual publication
  lags for each model. The unit never contacts a provider. The meter uses final values from the
  plant's data connection, with outages applied at the request vintage and hours ending by local
  midnight at the start of the slot day. This includes data through two days before the target.
- The unit uses the pinned facts and the newest configuration available by the slot and known at
  request creation. If that configuration is missing, it uses the earliest one available when
  the request started and records `configuration_assumed`. The site is the approved region
  location at run time and sets the cutoff at first daylight or local midnight when there is
  no daylight.
- Claim takes a lease on a due unit or reclaims an expired lease. Completion requires the same
  lease token and an unexpired lease.
- Each plant can have one open request. The last unit and its request finish in the same
  transaction. A request with no work left at creation is finished immediately.

## Running in the background

- The phase selects due pending or retry units and running units with expired leases from open
  requests on active, approved plants. Requests go oldest first, ties by request id. Within
  a request the newest target day and latest update time go first, ties by unit id.
- Retrospective runs last, after calibration and metering create due live jobs. Dispatch returns
  zero immediately if the transaction-scoped publication lock is busy. With the lock held, it
  locks the selected unit and samples the clock for the quiet check and `dispatched_at`. It checks
  PostgreSQL alone and sends at most one id per cycle, after commit.
- A held unit lease or a reservation less than five minutes old keeps another unit from being
  sent. Claim clears the reservation on yield, lease or completion. A completed unit cannot
  hold a reservation. Expiry allows redelivery.
- Live work has priority when a method slot, a collection job on the forecasts endpoint,
  an EPIAS collection job or a calibration run has a held lease or is eligible for publication.
  Dispatch and claim use the live selections at the current time and one unit's longest run
  ahead. Checking both times preserves priority for due EPIAS jobs whose retry window closes
  before the lookahead ends. A due method slot keeps priority while waiting for its Solcast
  collection.
- Each active, approved region protects the time from 10 minutes before through 45 minutes after
  every scheduled update, including both boundaries. A region with no schedule protects the
  default update time. A disabled schedule protects no times. The windows use the region's
  time zone and include nearby slots across midnight. Nonexistent local times are skipped.
- The worker takes the publication lock before checking live priority and whether another
  unit has a held lease or a current reservation. If either check blocks admission, it clears
  its own reservation and yields without spending an attempt. Once admitted it takes the plant
  locks, samples the clock again and checks whether it can lease the unit. A later quiet cycle
  can send a yielded unit again. The shared worker uses the 210-second actor limit and the unit
  may spend up to three attempts.
- A cycle that skips publication records success with zero published. Errors and stale phase
  status appear in delivery health. Live dispatchers run independently of past-day state.
  Live work that appears after the unit starts uses the shared thread after that job ends.

## Tests

The PostgreSQL tests in `tests/test_retrospective_*.py` cover vintage and live method parity,
period and authority, state constraints, lease reclaim, retry, and the read-only command.
`tests/test_retrospective_runner.py` covers reservation and claim, update windows, live priority
and its lookahead, concurrent dispatch and claim, and the shared worker.
