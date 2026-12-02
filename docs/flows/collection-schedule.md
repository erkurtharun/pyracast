# Configure forecast update times for a site

Workspace members can read a plant's forecast update schedule in Settings. Workspace administrators can enable or pause updates and save up to nine region-local `HH:MM` times.

## Entry points

- `GET|PUT /api/tenants/{t}/regions/{r}/collection-schedule/` uses `plants.schedule_views.CollectionScheduleView`. GET reads the saved schedule or the virtual default. PUT saves through `forecasts.schedule.configure_schedule`. Both serialize `plants.update_times.update_times`.
- The "Forecast update times" panel (`?view=collection`) polls every 30 seconds. It shows the state, "Last update" and "Next planned update". The form is read-only for workspace members who do not administer the workspace.

## Sequence

```mermaid
sequenceDiagram
    participant U as Forecast update times
    participant V as Route policy and view
    participant S as Schedule
    participant D as PostgreSQL
    U->>V: "GET on mount and every 30 s"
    V->>V: "Check session and workspace membership (401 or 403)"
    V->>S: "get_schedule"
    S->>D: "Read active tenant region, approved binding and saved schedule"
    alt "Region missing, trashed or in another tenant"
        V-->>U: "404"
    else "Active region found"
        V->>D: "update_times reads plant and last issued forecast"
        V-->>U: "200 with saved schedule or virtual default if no row exists"
    end
    U->>V: "PUT on Save"
    V->>V: "Check session (401), workspace administrator and CSRF (403)"
    V->>V: "Validate input shape and field limits (400 invalid_request)"
    V->>S: "configure_schedule"
    S->>D: "Begin transaction, lock tenant, recheck administrator, then lock active region and read approved binding"
    alt "Administrator access lost or active tenant region missing"
        S->>D: "Roll back"
        V-->>U: "403 or 404"
    else "Duplicate times, more than nine, invalid HH:MM or enabled without times"
        S->>D: "Roll back"
        V-->>U: "400 invalid_request"
    else "Valid schedule"
        opt "Enabled flag or sorted times changed, or no saved row"
            S->>D: "Upsert schedule, mark non-matching unclaimed jobs stale and record collection_schedule_updated"
        end
        S->>D: "Commit, with no writes if unchanged"
        V->>D: "update_times uses the region read under lock and reads plant and last issued forecast"
        V-->>U: "200 with update status"
    end
```

## Response

The nine fields are `enabled`, `times`, `timezone`, `effective_from`, `state`, `inactive_reason`, `last_success_at`, `next_collection_at` and `max_forecast_times`.

| Region and schedule | State | Inactive reason | Next planned update |
| --- | --- | --- | --- |
| Pending approval | `waiting_for_approval` | `not_approved` | null |
| Otherwise, approval is absent or applies to an earlier region revision | `paused` | `not_approved` | null |
| Approved at the current revision and saved schedule off | `paused` | `schedule_disabled` | null |
| Approved at the current revision, updates on and the plant has no method facts | `paused` | `not_started` | null |
| Approved at the current revision and updates on, with method facts or no plant row | `collecting` | null | Next scheduled local time after now and at or after `effective_from` |

For approved plants, all workspace members see the inactive reason in the status panel. An approved plant without method facts shows "Not updating", "Not planned" and "Pyracast has not started forecasts for this plant yet." Starting forecasts is a platform operator action.

"Last update" is the latest `issued_at` at or before the read across the plant's live, paid, issued forecasts. It is null before the first eligible issue. The update schedule and its response are independent of provider jobs, quotas and account state. `max_forecast_times` is always nine.

## Data

| Table | Use |
| --- | --- |
| `regions_region`, `connections_sitebinding` | Tenant, active region, timezone and revision of its approved binding |
| `forecasts_collectionschedule` | One saved schedule per region, holding `enabled`, sorted `times` and `effective_from` |
| `plants_plant`, `plants_plantmethodfacts`, `plants_methodissue` | Active plant, forecast enrollment and last issued forecast |
| `forecasts_collectionjob` | A changing PUT marks unclaimed jobs that no longer match as stale |
| `regions_auditevent` | A changing PUT records `collection_schedule_updated` |

`PlantQuerySet.forecast_enrollment` reads the active plant id and its enrollment flag in one statement.

## Authorization

GET requires workspace membership. PUT requires a workspace administrator and a valid CSRF token. The application rechecks membership under the tenant lock before locking the active region. Unknown, trashed and foreign-tenant regions return 404 after authorization.

## Failure paths

| Condition | Result |
| --- | --- |
| Missing or invalid input, duplicate times, more than nine times, or enabled with no times | 400 `invalid_request` |
| No session, insufficient workspace access or invalid CSRF token | 401 or 403 |
| Tenant or region lock exceeds the database limit | 503 `busy`, `Retry-After: 1` |
| Session advisory lock exceeds its limit | 429 `session_busy`, `Retry-After: 1` |

## Rules and invariants

- The saved times and switch govern provider collection. The morning forecast and its email
  use the plant's morning reference and the current location approval.

- With no saved row, updates are enabled at `PYRACAST_CUTOFF_LOCAL` (16:00 by default). Saving the same enabled flag and sorted times is a no-op. A changed schedule becomes effective at the save time, so earlier slots are not backfilled.
- Provider collection applies its quota to its clock. An administrator can save times and the automatic-update switch while approval is pending.
- The tenant lock precedes the region lock. The PUT response uses the region and approved binding read under that lock. The collection scheduler and claim serialize with saves through the region lock. Existing running jobs keep their leases.
- When enabled, an unclaimed job is retained if its local clock is in the saved list or it is a nightly history job. Disabling marks all unclaimed jobs stale. The collection scheduler and claim still apply their own eligibility, cadence and retry rules.

## Tests

- `tests/test_update_times_answer.py`, `test_collection_schedule_contract.py` and `test_collection_status.py` cover the customer fields, forecast eligibility, saved times and provider independence.
- `tests/test_collection_schedule.py`, `test_collection_state.py`, `test_nightly_solcast.py` and `test_collection_calendar_windows.py` cover saves and scheduler or claim outcomes. `tests/test_workspace_authorization.py`, `test_route_policy.py` and `test_trash_api.py` cover access.
- `web/tests/collection-status.spec.ts` checks the status and both time rows at phone width.
