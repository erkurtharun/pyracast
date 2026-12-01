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

## Eligibility and inputs

The plant needs a current tracking configuration, collection eligibility and at least one
scheduled update time. The period starts on the later of 2026-04-04 and 60 days after the
recorded history start. It ends by yesterday, before the first live issued target day. Every
scheduled slot for an eligible day must be strictly before the first live method job, or before
the latest facts revision if no job exists. Requests store update times in ascending order and
allow up to 1,000 day and time combinations. A local time skipped by a clock change creates no unit.

The request creation time bounds stored weather acquisitions and meter and outage evidence.
Target weather uses the same gate runs and fallbacks as a live issue, with the usual publication
lags for each model. The unit never contacts a provider. The meter uses final values from the
plant's data connection, with outages applied at the request vintage and hours ending by local
midnight at the start of the slot day. This includes data through two days before the target.
The unit uses the pinned facts and the newest configuration available by the slot. If that
configuration is missing, it uses the earliest one available when the request started and
records `configuration_assumed`. The site is the approved region location at run time and sets
the cutoff at first daylight or, when there is no daylight, local midnight.

## Data and failure paths

| Table | Use |
| --- | --- |
| `method_forecasts_retrospectiverequest` | Plant, pinned facts, actor, dates, update times, creation vintage and completion. One open request per plant. |
| `method_forecasts_retrospectiveunit` | A target day and slot, lease, attempt count, outcome and refusal reason. |
| `plants_methodissue` | Immutable successful values and their recorded inputs, under the shared plant, version, slot and day key. |

Start refuses stale facts, an open request, invalid days or times, and a busy or inactive plant.
A held issue key completes a unit as `already_there`. A request with no work left is finished
in the same transaction as its last unit. Claim and completion lock the tenant, region, plant,
unit and request, and completion checks that the lease is still owned. Transient failures
use up to three attempts. A refusal stays on the unit and stores no issue.

## Tests

The PostgreSQL tests in `tests/test_retrospective_*.py` cover vintage and live method parity,
period and authority, state constraints, lease reclaim, retry, and the read-only command.
