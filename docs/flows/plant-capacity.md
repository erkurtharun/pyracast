# Plant capacity over time

A plant has one dated list of panel capacities in MWp and grid export limits in MW. The first
declaration requires both values and defaults the first capacity day to the declared production start.

## Settings

The Capacity panel follows Technical details. The server labels the newest-first rows as planned, current or past. Each past row ends the day before the next row begins. Viewers and blocked administrators read the same dates and figures.

An editing workspace administrator can add a change or tap a row marked with a chevron to correct it. While one inline form is open, the other rows remain readable as text and the Add action is hidden. Cancel returns focus to the selected row if it is still listed, or to Add.

Add starts on the plant-local day. Untouched fields follow the values in force on the chosen day in the displayed list, including after a poll. Date changes and polls preserve typed fields, and polls preserve focus and field errors. Correction starts with the selected row's values. An occupied day links to its correction and transfers only typed fields.

A correction conflict refreshes the list and focuses the notice. If the row was deleted, the form becomes Add and keeps only the typed fields. Delete previews the preceding values or the resulting gap and names any equal neighbour that will be merged. A delete conflict refreshes the rows and asks for confirmation again if deletion is still allowed.

Each operation uses the revision it was opened or confirmed on. An unanswered save repeats the original body and revision. After success, a stale poll cannot replace newer capacity or technical details. The portfolio and technical CSV use the current row. Outage panel and export ceilings use the capacity in force on the plant-local start day, with the earliest row as the fallback before the first change.

## Entry points

- Workspace reads include capacity in GET /api/tenants/{tenant}/sites/ and GET
  /api/tenants/{tenant}/regions/{region}/plants/. Site and plant creation declare the first row.
- POST /api/tenants/{tenant}/regions/{region}/plants/{plant}/capacity/ calls
  `pyracast.plants.capacity.save_capacity`. Every `add`, `correct` or `delete` sends the seen
  `revision`. Correct and delete identify an `entry`. Add and correct send `first_day` and
  both capacities.
- The console's plant review at /admin/plants/{region}/ shows the list. Add plant at
  /admin/workspaces/{tenant}/plants/new/ declares the first row. Edit plant at
  /admin/plants/{region}/details/ can correct that row before first approval and lists later rows.
- `src/pyracast/plants/management/commands/configure_plant.py` accepts capacity options at
  creation. Those options are refused with `--plant-id`.

## Sequence

```mermaid
sequenceDiagram
    actor A as Workspace administrator
    participant API as Capacity API
    participant S as Save capacity
    participant DB as PostgreSQL
    A->>API: POST operation and seen revision
    API->>API: Check access, plant scope and input
    API->>S: Save one row change
    S->>DB: Begin, lock workspace, recheck membership, lock active region and plant
    S->>DB: Read latest and, if different, seen revision
    S->>S: Compare the target row and validate the resulting list
    alt Refused
        S-->>API: Roll back and return error
    else Identical retry or no change
        S-->>API: Current plant without writes
    else Changed
        S->>DB: Insert new revision and rows, record capacity change event
        S->>DB: Supersede open calibration runs and record completion events
        opt Values changed in processed outage history
            S->>DB: Rewind scan, flag affected signals and queue recheck
        end
        S->>DB: Commit
        S-->>API: Current plant
    end
    API-->>A: 200 with plant and latest list, or error
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `auth_user`, `accounts_membership`, `accounts_tenant` | R | Active workspace membership is rechecked under the workspace lock. |
| `regions_region`, `plants_plant`, `plants_plantconfiguration`, `plants_plantsubmission` | R | Capacity saves lock the active region and plant. Reads include the time zone and technical declaration. |
| `plants_plantcapacity`, `plants_plantcapacityrow` | R/W | Read the seen and latest lists and allocate new entry IDs. Write a full list on each changed revision. |
| `plants_plantevent`, `plants_calibrationrun` | W, R/W | Record the capacity change and the runs it superseded. |
| `connections_sitebinding`, `metering_epiasconnection`, `metering_epiasconnectionrevision` | R | Installation date and connected meter bound the scan's history. |
| `incidents_outagedetectionscan`, `incidents_outagecandidate`, `incidents_outagecandidateevidence` | R/W | Queue the rewind and version the affected pending signals and their evidence. |
| `plants_methodissue`, `method_forecasts_retrospectiverequest` | R/W | The forecast and retrospective flows record and read capacity pins. |
| `incidents_plantincident`, `incidents_incidentrevision` | R/W | The outage flow records and reads the declared panel capacity. |

## Authorization

- Active workspace members can read capacity. The capacity API requires the workspace
  administrator and rechecks the role while holding the workspace lock.
- The platform administrator uses the MFA-gated console to read capacity, declare it on Add
  plant and correct the earliest row before first approval. After approval the console shows
  capacity read-only.
- Suspended plants can be read and refuse capacity saves. Trashed plants are outside the active
  region scope for reads and saves.

## Failure paths

| Condition | Result |
| --- | --- |
| Signed out, missing or stale CSRF token | `401 not_authenticated` or `403 csrf_failed`, respectively |
| No active workspace membership, or member without the administrator role tries to save | `403 membership_required` or `403 workspace_admin_required`, respectively |
| Region or plant missing, outside the requested scope or trashed | `404 not_found` |
| Unsupported method, malformed JSON | `405 method_not_allowed` or `400 bad_request`, respectively |
| Invalid input, unknown revision or entry, nonpositive or nonfinite capacity | `400 invalid_request` |
| Duplicate day, equal neighboring values, or no row in force today after the change | `400 invalid_request`. A duplicate day identifies the existing entry. |
| Suspended plant | `400 plant_edit_blocked` |
| Another save changed or deleted the targeted row | `409 capacity_entry_changed` with the entry and current plant, unless the requested result already holds |
| Database lock timeout, deadlock or canceled query | `503 busy`, `503 database_conflict` or `503 request_timeout`, respectively |
| Console capacity form invalid or details form stale | HTTP 400 form page. A stale form uses `conflict`. |
| Console details page opened or submitted after the plant's first approval | HTTP 404. |
| Capacity changed since the console approval page opened | HTTP 400 review page with the `conflict` refusal message. |
| Cutover preflight fails | Migration raises `RuntimeError` with plant IDs and failed rules before schema changes. |

## Rules and invariants

- Every row starts on or after production start. Capacity saves and declaration edits take the same workspace, region and plant locks. A pending console correction validates the new production start and capacity list together.

- The row in force is the last start on or before the plant-local day. Before the first row
  there is no capacity. The API returns newest first with current, planned and past states.
- Each revision is immutable. Both values must be finite and positive. Start days are unique,
  adjacent pairs differ, and one row must be in force today. A stale save can preserve changes
  to other rows. Deleting between equal neighbors keeps the earlier neighbor.
- Approval checks the capacity values shown during review. A live issue pins the newest list
  recorded by its slot. A retrospective request pins the list seen at request time, and recorded
  replay uses the issue's pin. History starts at the later of the first capacity day and the
  facts history start. Background forecasts use the list held at snapshot collection.
- An outage records the panel capacity in force at its local start, using the first row for
  earlier starts. Scenario scaling uses that recorded value as the denominator. Production
  plausibility uses the capacity in force on the observed day.
- Every changed save supersedes pending or running calibration runs. An effective change in
  processed outage history queues a recheck within the scan's history limit. The scan can
  rewind further to the start of an active stop or overlapping baseline within that limit.
- Before schema changes, `src/pyracast/plants/migrations/0017_plant_capacity.py` validates the
  latest dated list wherever facts exist. A configured plant requires facts and a current
  configuration matching today's pair, as must any submission awaiting approval for that
  plant. An unconfigured plant requires a submission with both values. The cutover copies
  facts revisions, links existing issues and retrospective requests by their original facts
  revision, and preserves the panel value from each outage's declared configuration.

## Tests

- `tests/test_plant_capacity.py` covers access, validation, concurrent saves and immutable lists.
- `tests/test_site_onboarding.py` and `tests/test_admin_plant_console.py` cover declaration,
  pre-approval correction and stale approval.
- `tests/test_capacity_pins.py` and `tests/test_capacity_readers.py` cover forecast pins,
  retrospective replay, outage rechecks, calibration, background forecasts and production.
- `tests/test_capacity_migration.py` covers backfill and refusal before schema changes.
