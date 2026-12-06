# Collect EPIAS reported production and settlement injection

The dispatcher's `metering` phase (every poll, default 30 s) turns each enabled EPIAS connection into daily `realtime_generation` jobs and monthly `settlement_injection` jobs, then sends up to 100 due foreground job ids to the `collect_epias` actor. The worker leases one job, fetches EPIAS with the platform-wide credentials, stores one hashed `EpiasSnapshot` per target day and attempt, sets the job outcome and, in the same transaction, records a calibration preparation request. There is no screen or endpoint: results surface in the production-history read, the EPIAS status read and the admin operations page.

## Entry points

- Dispatcher phase `metering`: `src/pyracast/orchestration/dispatcher.py` `phases` calls `src/pyracast/metering/runtime.py` `dispatch_epias`, which runs `pyracast.background.failures.publish_after`: `src/pyracast/metering/scheduler.py` `enqueue_due_epias_jobs`, then `src/pyracast/metering/jobs.py` `pending_epias_ids` (at most 100, oldest `available_at` first) and `actor.send` for each id. Command: `src/pyracast/orchestration/management/commands/dispatch.py`.
- Actor `collect_epias` (queue `epias`, `max_retries=0`, time limit 210 s) is the `METERING` kind of `src/pyracast/orchestration/kinds.py`, consumed by the `worker` command (`src/pyracast/orchestration/management/commands/worker.py`; `epias` is in the default queues); `runtime.deliver_epias` calls `jobs.run_epias_job`.
- Initial backfill jobs are also created outside the dispatcher by `scheduler.enqueue_connection(..., initial=True)`: from `src/pyracast/metering/operations.py` `connect_epias` (owned by `epias-connection`) and from `src/pyracast/plants/operations.py` `_save_configuration` whenever a plant with an enabled connection gets a new configuration (`revise_plant`, `activate_submitted_plants`; owned by `plant-configuration-revision`). The next dispatcher cycle sends them.
- External: EPIAS CAS `giris.epias.com.tr/cas/v1/tickets` and transparency `seffaflik.epias.com.tr/electricity-service/v1/generation/data/{realtime-generation, injection-quantity, injection-quantity-powerplant-list}` via `src/pyracast/epias.py` `EpiasClient`, built once per process by `src/pyracast/metering/client.py` `get_epias_client` from `PYRACAST_EPIAS_USERNAME` and `PYRACAST_EPIAS_PASSWORD` (read from the environment in `settings.py`). The plant-list lookup runs in the dispatcher process, the data fetches in the worker.

## Sequence

```mermaid
sequenceDiagram
    participant D as dispatcher
    participant S as scheduler
    participant DB as PostgreSQL
    participant E as EPIAS
    participant Q as RabbitMQ
    participant W as run_epias_job
    D->>S: "enqueue_due_epias_jobs(now)"
    loop each enabled connection of an active plant, not backed off
        opt no settlement id, last check over 1 day, configuration current, inside nightly window
            S->>E: "CAS ticket, GET injection-quantity-powerplant-list (one download per run), match EIC (no lock held)"
        end
        S->>DB: "lock Region, Plant, EpiasConnection, store settlement id"
        S->>DB: "get_or_create initial 90 days + 12 months if oldest slot missing"
        S->>DB: "get_or_create 7 daily + 2, 3 or 12 monthly jobs inside 00:00-09:00 window"
        S->>DB: "get_or_create repair jobs for uncollected days 8 to 90 and months 4 to 12 back"
    end
    Note over S: a connection that raises is logged and skipped for 15 minutes, the others go on
    D->>DB: "pending_epias_ids: fail jobs past retry_until, select 100 due ids"
    D->>Q: "collect_epias.send(job_id) per id, also when scheduling raised"
    D->>DB: "record_dispatch_phase(metering, error, published)"
    Q->>W: "deliver_epias(job_id)"
    W->>DB: "claim: lock Region, Plant, Connection, Job, then check"
    alt not due, leased or terminal
        W-->>Q: "return, nothing written"
    else not current, past retry_until or attempts exhausted
        W->>DB: "superseded or failed"
    else lease granted
        W->>DB: "running, attempts + 1, lease 5 min"
        W->>E: "CAS ticket (cached), paginated POST for day or month"
        alt EpiasError, identity mismatch or unexpected exception
            W->>DB: "_finish_failure: pending with backoff, failed or superseded"
        else response accepted
            W->>DB: "_publish: relock, lease, currency recheck"
            W->>DB: "insert EpiasSnapshot per day, set succeeded, pending, failed or awaiting_publication"
            W->>DB: "request_preparation in the same transaction, one attempt after commit"
        end
    end
```

## Data

| Table | R/W | What |
|---|---|---|
| `metering_epiasconnection` | R/W | Enabled, revision, `provider_plant_id`, EIC; scheduler writes `settlement_plant_id` and `settlement_checked_at`; row lock |
| `metering_epiascollectionjob` | R/W | Created by `get_or_create` on the slot key; lease, `attempts`, `available_at`, `retry_until`, `status`, `last_error`; bulk expiry in `pending_epias_ids` |
| `metering_epiassnapshot` | R/W | One per job, attempt and target day: filtered raw rows, normalized readings, `content_sha256`, `complete`, `available_at` |
| `regions_region` | R | Row lock (first in order), `timezone`, `deleted_at`, approval state through `binding_is_current` |
| `plants_plant`, `plants_plantconfiguration` | R, W | Row lock, `current_configuration`, `configuration_is_current`; `calibration_preparation_due_at` is set by `request_preparation` |
| `connections_sitebinding`, `connections_provideraccount` | R | `binding_is_current` inside `configuration_is_current` |
| `plants_calibrationrun`, `plants_calibrationactivation`, `plants_plantevent` | R/W, R, W | Written by the preparation that follows the commit (or the dispatcher's calibration phase), outside the job transaction: it skips while a run is `pending` or `running`, compares earlier runs of the latest activation, then may insert a pending run and a `calibration_scheduled` event |
| `forecasts_dispatcherstatus` | W | `record_dispatch_phase("metering", ...)` after every cycle |

## Authorization

- No user principal. Tenant scope follows job -> connection -> plant -> region; every write is keyed by that job or connection. Which EPIAS plant feeds a plant was fixed by the platform administrator in `connect_epias`; each job pins that identity in `provider_plant`.
- The scheduler only takes connections with `enabled=True` on plants whose region is not trashed, and `enqueue_connection` requires a current configuration (`plants/operations.py` `configuration_is_current`).
- `jobs._current` checks under the row locks at claim, after failure and at publication that the connection is enabled, its revision matches, the plant ID and EIC match (settlement ID for settlement jobs), and the configuration is current.
- Lease ownership (`_owns`: running, same token, unexpired) is rechecked under lock before any failure or publication write.
- One platform credential pair is shared by all tenants. It is sent only in the login form to the fixed CAS host; the ticket goes only in the `TGT` header to the fixed data host. `EpiasClient` follows no redirects and rejects responses echoing the username, password or ticket (`unsafe_epias_response`).
- Database: `epiascollectionjob_slot_uniq`, `epiassnapshot_job_attempt_target_date_uniq`, status, source and `epiascollectionjob_lease_chk` constraints, deferred composite FKs pinning snapshot -> job -> connection, configuration and plant (declared in `src/pyracast/schema_objects.py`), and the `epiassnapshot_immutable` trigger that refuses every update of a stored snapshot.

## Failure paths

| Condition | Result |
|---|---|
| One connection raises while scheduling | Logged as `metering_connection_failed item=connection:<id>`, the connection is skipped for 15 minutes in that process, the others are scheduled and due ids are still sent; `DispatcherStatus.last_error` = `items_failed:<n>`, admin "dispatcher phases" check; a one-shot `dispatch` exits with `CommandError` |
| Scheduling fails outside a single connection | Due ids are still sent; the phase records the exception class |
| `actor.send` raises (RabbitMQ unavailable) | Remaining ids are not sent and the phase fails with the exception class; jobs stay `pending` and are resent next cycle |
| Queue holds 1,000 or more messages | Publication is skipped with a `publication_skipped` warning; ids stay in the database |
| Settlement lookup fails with `EpiasError` | `settlement_plant_id` stays null, the failure is logged (`epias_settlement_lookup_failed`) and the check is retried after 1 hour; finding nothing or an ambiguous EIC stamps `settlement_checked_at` = now and retries after 1 day, inside the window |
| Job or a parent row missing, job not due, leased or terminal | `claim_epias_job` returns None, nothing written |
| Lock timeout or deadlock in `claim_epias_job` | The delivery ends normally with `job_claim_contended` (`worker-runtime`); the job is left as it was for a later metering phase |
| Connection disabled or changed, configuration replaced, location trashed, or region binding no longer current | `superseded`, terminal |
| Past `retry_until` at claim, before the request or in `pending_epias_ids` | `failed`, `retry_window_expired` (a credential error stays the job's error) |
| Job claimed again after three attempts, for example after its third lease expired (yesterday's nightly job is exempt) | `failed`, `attempts_exhausted` |
| Credentials missing or rejected (`epias_credentials_missing`, `epias_credentials_rejected`) | The attempt is returned and the job waits 15 minutes; the error stays the job's `last_error` and its outcome when the window ends; a rejected sign-in stops further sign-ins of the process until it restarts |
| HTTP 408, 425, 429, 5xx except 501/505, 401 from a data endpoint, transport error, schema, interval, unsafe-response or `epias_deadline_exceeded` errors | `pending` with backoff (`Retry-After` honored on 429/503; windowed jobs wait at least 30 minutes), `epias_provider_failure`; `failed` when the budget or window ends |
| Any other unexpected HTTP status (for example 400, 403, 404, a redirect) or an answer above 32 MiB | `failed`, `epias_provider_failure` |
| Response plant, day, source kind or period differs from the job | `epias_response_identity_mismatch` raised, recorded as `epias_provider_failure`, retried like a provider failure |
| Lease lost before a failure or publication write | Response discarded, nothing written; the job stays `running` until it is due again and `pending_epias_ids` resends it (`interrupted_metering` in admin health) |
| Realtime day incomplete (not 24 hourly labels with totals) | Snapshot kept, `partial_data`; yesterday's nightly job retries every 30 min to 09:00, older windowed days every 30 min, backfill days after 30 then 60 min; `failed` after three attempts |
| Settlement period empty or incomplete | Snapshots kept, job ends `awaiting_publication` with `unpublished_data` or `partial_data`; only a later nightly job refetches, and only for the last 2 (Monday 3) months |
| The preparation after the commit raises | Snapshots and the job outcome stand; the failure is logged and the plant is prepared again an hour later |
| An exception while fetching, validating or publishing a claimed attempt | `metering_job_failed job=<id> attempt=<n> error_type=<class> origin=<module>:<line>:<function>` is logged at ERROR, never the exception message |

## Rules and invariants

- Row-lock order: Region, Plant, EpiasConnection, EpiasCollectionJob. No lock is held during EPIAS calls (the settlement lookup runs before the scheduler transaction). `request_preparation` only updates the already locked plant row; the preparation after commit takes Tenant, Region and Plant in its own transaction. The bulk expiry in `pending_epias_ids` is a plain `UPDATE` without parent locks or a currency check.
- Nightly window: region-local 00:00 (first existing half hour) to 09:00 (`collection_window.nightly_window`); no daily jobs if the connection changed inside tonight's window. Nightly claims and retries are independent of the forecast schedule. Target days are counted in Europe/Istanbul.
- Daily run: yesterday plus six older days and, once a settlement id is known, 2 settlement months (3 on Monday, 12 if the revision has no other settlement jobs); every job gets `retry_until` = 09:00. Only yesterday's realtime job retries without an attempt cap; claiming a windowed job pushes `available_at` 30 min forward.
- Repair: inside the window, a realtime day 8 to 90 days back or a settlement month 4 to 12 months back that has no snapshot for the current revision and configuration and no open job gets a job, newest first, at most 31 jobs per connection and night in that range, and at most 3 nights per slot whose repair failed after a request; it has the window's `retry_until` and three attempts.
- Initial backfill: 90 realtime days and 12 completed months keyed on `scheduled_for = max(connection.updated_at, configuration.created_at)`, so repeated scheduling is idempotent; it is re-run whenever the oldest day or month slot is missing for the current revision and configuration. Initial jobs enter shared background admission. The previous-day realtime slot with a nightly deadline stays in the foreground. A nightly replay promotes only that slot. Other initial slots keep their classification, and newly scheduled rolling and repair work stays in the foreground. Both publishers use `collect_epias`. The worker rechecks shared admission before claiming a background row.
- `succeeded`, `failed`, `superseded` and `awaiting_publication` are terminal. Slots are looked up by key whatever their status, so a terminal slot is never retried; new work needs a new `scheduled_for`, connection revision or configuration.
- `retry_until` is checked at claim, before the request and when a retry is scheduled, not at publication: a response requested before 09:00 is still stored after it.
- Settlement requests cover one calendar month (at most 31 days) with page size 100; realtime requests cover one day. A sign-in or page request starts only within 100 s of the job's start, and each answer is read within 30 s. The CAS ticket is reused for 7,140 s per process and dropped on any 401 or 403.
- Snapshots are never updated; a retry writes a new row per attempt. Missing hours stay missing, not zero; readings use `hour-start-istanbul-v1`.
- Leases last 5 minutes; every step adds monotonic elapsed time to `now`. Dramatiq never retries; the dispatcher resends due ids every cycle and the claim discards duplicates.
- EPIAS jobs use no Solcast quota and have no request budget of their own, but scheduling and `_current` need the region's provider binding to be current (`pyracast.connections.currency.binding_is_current`).
- `delivery_health` counts `overdue_metering`, `interrupted_metering` and `failed_metering` (failed jobs scheduled in the last day); `awaiting_publication` is not counted.

## Tests

- `tests/test_claim_contention.py`: a delivery behind a held region lock ends without claiming.
- `tests/test_metering.py`: scope, duplicate workers, lease expiry, failure redaction, identity mismatch, supersession, partial data, purge during claim or scheduling. `tests/test_metering_nightly.py`: window, deadlines, 30-minute retries and collection while forecasts are paused. `tests/test_metering_repair.py`: repair horizon, nightly cap, three repair nights.
- `tests/test_metering_settlement.py`, `tests/test_metering_history_backfill.py`: monthly split, unpublished settlement, EIC lookup outside locks, 90-day and 12-month backfill idempotency, backfill after a configuration revision, publication standing while preparation raises.
- `tests/test_epias.py`, `tests/test_epias_settlement.py`, `tests/test_epias_credentials.py`, `tests/test_epias_deadline.py`, `tests/test_collection_window.py`: client parsing, pagination, TGT reuse, redaction, credential outcomes, request and body deadlines, window edges. `tests/test_metering_runtime.py`: credentials cache, duplicate dispatch through the stub broker, opt-in RabbitMQ delivery (`PYRACAST_LIVE_QUEUE=1`). `tests/test_epias_live.py`: captured-fixture replay and opt-in live check (`PYRACAST_EPIAS_LIVE=1`).
- Phase level: `tests/test_dispatch_isolation.py` (a failing connection does not stop the others or publication, one settlement list per run, short retry after a failed lookup), `tests/test_dispatch_resilience.py` (with `dispatch_epias` mocked). Health counters: `tests/test_delivery_health.py`, `tests/test_admin_health_queries.py`, `tests/test_admin_health_views.py`.
- Gaps: no test pins what `dispatch_epias` does when `actor.send` raises; the America/New_York test (`test_metering.py` `test_daily_slot_uses_region_night_independently_of_forecast_times`) pins window, `scheduled_for` and target days only at a moment where region and Istanbul dates agree, so none separates Istanbul from region-local target days; none for a lease expiring during a multi-page fetch, or recovery after a binding was briefly not current. No Playwright coverage (no UI); `web/tests/epias-production.spec.ts` covers the production screen with mocked APIs.

## First KGÜP source and coverage

An approved plant in `Europe/Istanbul` with an enabled EPİAŞ production connection enters automatic verification. Pyracast uses the connection's exact plant EIC to find the plant in the dated market catalog, obtains its complete set of settlement units (UEVÇBs) and verifies a single organization for every unit ID and EIC. The existing connection is sufficient when the catalogs agree. Each archived delivery date is checked against that date's market units and organization memberships. Overlapping mappings within one workspace cannot assign the same unit to different plants. [EPİAŞ UEVÇB listing](https://seffaflik.epias.com.tr/electricity-service/technical/tr/index.html#_uevcb-list) and [first KGÜP service](https://seffaflik.epias.com.tr/electricity-service/technical/tr/index.html#_dpp-first-version).

Collection starts with up to 365 recent delivery dates for an automatic mapping. The first dispatcher cycle from 00:00 Türkiye time creates that day's plan job if it is missing. A job created for the current delivery day gets a deadline at 09:00 the next day whether the dispatcher or a backfill creates it. Newly queued older days have no daily deadline. Each lookup and plan request uses the delivery date. Reservation and claim admit only delivery days that have begun. An existing future job keeps its schedule and first becomes eligible at the later of its midnight and its available time. When the daily window closes, ordinary daily jobs join the historical queue for the same plant, mapping and date with three new attempts. A superseded job for an unarchived date can resume when its plant and mapping regain eligibility within the collection window. The dispatcher reserves one due plan job per cycle, with historical work after daily jobs and discovery.

A refused request, an exhausted attempt budget, or a final unpublished or incomplete reply can schedule up to three automatic returns on the same job. Each allows one chargeable attempt after a pause of at least one, six, or 24 hours from the preceding ending. A returning daily job keeps its priority until its window closes and carries its remaining attempt into the historical queue. The missing day must lie within the plan page's 366-day history at the scheduled return time, with a mapping free of review holds. For an unpublished or incomplete reply, the scheduled return and its claim must both fall before 09:00 Türkiye time on the third day after delivery. The worker checks the provider gate, mapping, archive and time limits again before issuing a request. A lost lease spends the attempt. A rate limit or credential pause returns it and preserves an existing publication deadline.

A job ends awaiting publication for an unpublished or incomplete plan, and failed for refusals or exhausted attempts, when no automatic return is available. **Try N days again** requeues eligible final days and retains their spent return count. Jobs that already used returns get the three ordinary capped attempts after a manual retry. Automatic verification that exhausts its attempts stays failed and needs operator review.

The worker log records the failed call and its HTTP status or transport class even when the worker loses its lease. An attempt that finishes under its lease replaces the job's previous call and status. Success or an outcome without a failed request clears both fields.

Official plan collection and discovery share the provider's Retry-After deadline and wait 15 minutes when a 429 omits it. The shared wait still applies if a mapping or connection changes during the request or the day has already been archived when the worker finishes. A 429 also delays the individual job by at least 30 minutes for collection or one hour for discovery, without using an attempt. A job superseded during that request keeps its delay and remaining attempts if it later resumes. The collection delay carries over into the historical queue when the daily window closes. Measured production and forecast jobs can proceed independently.

Each saved hour sums the verified units' solar plan in MWh. Every unit must cover the complete local day, report a solar quantity equal to its total and contain no other nonzero fuel quantity. Explicit zero is valid. An empty reply, a partial reply and a transport failure leave the existing archive intact and have distinct statuses. Each snapshot records its unit identities, retrieval times and normalized hours. Verified changes append a revision. EPİAŞ added the first version view in December 2024. Historical coverage depends on the records returned for each unit and date. [KGÜP response schema](https://seffaflik.epias.com.tr/electricity-service/technical/tr/index.html#_kgupdatadto) and [EPİAŞ 2024 activity report](https://www.epias.com.tr/wp-content/uploads/2025/04/4-2024-Yili-Yonetim-Kurulu-Faaliyet-Raporu.pdf#page=31).

Platform administrators open **Plant schedule (KGÜP)** from plant setup, past-day estimates, or the console overview when a plan step is waiting for them. **Action needed** appears first when a mapping needs review, automatic verification stopped, the EPİAŞ connection is missing, stored plans need a measurement basis, or plans were not received. A mapping change calls for review when the preferred mapping for a day from the start of the history window through today is on hold and has no stored plan for that day. **Review mapping** opens the market catalog. **Try N days again** requeues eligible missed days through today and skips dates on hold. **Past plans** shows a count for days in the history window covered by the mappings the collector can use, starting with the first covered day. A day waiting for an automatic return counts as collection in progress. A progress bar appears while days are waiting and collection can continue. When collection settles or is blocked, the count appears alone. The page skips the coverage section when collection is blocked and no dated coverage is available.

A platform administrator can confirm what stored plans measure from the mapping's first day. The scope ends before the next confirmed period or the mapping's end. If a different basis already starts on the first day, the earlier confirmation stands. If the mapping is no longer active, the form returns to the schedule page and reports the change. **Advanced options** offers dated confirmation with a required date and explains that it applies until the next confirmed period. Both forms report how many stored plan days their confirmation covers. The advanced list shows the effective periods up to the mapping's end and retains all confirmation records. The [comparison](forecast-performance.md) uses the applicable basis for scoring.

**Advanced options** shows the delivery date and save time of the latest saved plan when an archive exists. It also opens the market catalog, dated mappings and archive rechecks. An archive recheck verifies the saved day's identity even when its mapping is on hold or the day was first saved on a return. If its lease attempts run out, it ends with `attempts_exhausted`. If automatic matching needs review, the history view links directly to the catalog. Search by organization and effective date, choose the intended unit and confirm the dates. The selected identifiers carry forward and saving rechecks them. A manual mapping takes precedence for collection and comparison on its effective dates. Automatic collection and archives remain available on dates outside that period. Removing the manual override restores the applicable automatic mapping. A superseded return stays off the queue while that mapping is on hold. Revocation retains the removed mapping's archive until region purge.

Choose a date range under **Past plans** in **Advanced options** and use **Fetch missing days**. Each request covers up to 366 days through today and requires a verified mapping for every selected day. Collection runs in the background. Refresh progress to see archive counts, active jobs, publication gaps and failures for the selected dates.

**Collect history for these dates** queues missing or failed days within a fully mapped range of up to 366 days. **Verify a saved day again** checks an archived day, at most once per hour. Identical results reuse its snapshot. A verified correction preserves the previous version.
