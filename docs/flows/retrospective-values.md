# Past-day forecast calculations

Past-day calculations use the forecast method at the plant's scheduled update times on the
day before each target date. A successful calculation stores one retrospective issue for the
target day, with the actual calculation time. Live forecasts, publication and delivery continue
to use live issues.

## Entry points

- `start_retrospective` records a request from an active platform administrator and creates its
  units in one transaction. The caller supplies the facts revision it reviewed.
- `deliver_retrospective_unit` claims and computes a single stored unit. There is no automatic
  dispatch in this flow.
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
    participant C as Unit caller
    participant S as forecast_method_status
    A->>R: Start with the reviewed facts revision
    R->>P: Lock tenant, region and plant. Check facts, period, days and times.<br/>Save request and units in one transaction.
    C->>R: Deliver one unit
    R->>P: Lock tenant, region, plant, unit and request in order and claim a lease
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
| `method_forecasts_retrospectiveunit` | A target day and slot, lease, attempt count, outcome and refusal reason. |
| `plants_methodissue` | Immutable successful values and their recorded inputs, under the shared plant, version, slot and day key. |

## Authorization

Starting a request and running the command require an active platform administrator. Unit delivery
and page reads check no user and have no application callers yet. Calculation runs only on explicit
invocation. Customer screens, APIs and email do not read retrospective rows.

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
| Plant trashed, region under review or request closed at claim or completion | Leave data untouched. |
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

## Tests

The PostgreSQL tests in `tests/test_retrospective_*.py` cover vintage and live method parity,
period and authority, state constraints, lease reclaim, retry, and the read-only command.
