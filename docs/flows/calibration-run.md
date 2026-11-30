# Prepare or request a calibration run and fit it in a worker

New evidence (production writes, EPİAŞ and estimated-actual acquisitions, historical restores, incident revisions, automation, finished runs) records a durable preparation request on the plant; `prepare_calibration` then creates a pending `CalibrationRun` pinned to its inputs. A workspace administrator can also request one by API or command. The dispatcher's `calibration` phase prepares due plants and requests, then publishes up to 100 pending or lease-expired runs per tick; the `calibrate_plant` actor claims a five-minute lease, rebuilds the pinned dataset, fits one factor and stores `ready`, `rejected`, `insufficient`, `failed` or `superseded`. Manual activation is the separate flow `calibration-activation`; automatic promotion runs in a savepoint of the worker's terminal transaction.

## Entry points

- Screen: `Calibrations` (`web/src/features/calibration/calibrations.tsx`) polls `GET .../calibrations/` every 60 s and shows each run's state with the "In use" mark, not its selection state. A blocked run's detail offers "Calculate new calibration for {start} – {end}" for the same window only when `requestState` (`web/src/features/calibration/model.ts`) predicts that `request_calibration` accepts it.
- `POST /api/tenants/{t}/regions/{r}/plants/{p}/calibrations/` -> `CalibrationsView.post` (`src/pyracast/plants/api.py`) with `CalibrationInput` (`plants/serializers.py`) -> `request_calibration` (`plants/operations.py`); 202 `CalibrationOutput`.
- Command `calibrate_plant --username --plant-id --configuration-id --start-date --end-date [--run]` (`plants/management/commands/calibrate_plant.py`): same operation; `--run` calls `run_calibration` in-process, without RabbitMQ.
- `request_preparation` (`plants/preparation.py`) callers: `change_production` and `import_observations` (`plants/production_changes.py`), EPİAŞ job end unless superseded (`metering/jobs.py`), a succeeded estimated-actuals collection (`PlantPublication.actuals_published` in `plants/publication.py`), a restored estimated-actuals snapshot (`request_region_preparation`, `forecasts/snapshot_restore.py`), `incidents_changed` (`plants/preparation.py`, from `incidents/operations.py`), `set_calibration_automation` (`plants/automation.py`, flow `calibration-automation`) and `_follow_up` (`plants/training.py`). Each sets `plants_plant.calibration_preparation_due_at` in the caller's transaction and attempts preparation after commit.
- Dispatcher phase `calibration` (`orchestration/dispatcher.py`, third of five) -> `dispatch_calibrations` (`plants/runtime.py`): `prepare_due_calibrations` (flow `calibration-automation`), `prepare_requested_calibrations` (up to 100 due plants without an open run), then `pending_calibration_ids` (oldest 100, live plants and regions only) and `actor.send` for each id.
- Actor `calibrate_plant` (`orchestration/kinds.py` `CALIBRATION`, queue `calibration`, `max_retries=0`, time limit 210 s below the 5-minute lease from `background/deadlines.py`) -> `deliver_calibration` -> `run_calibration`; consumed by `worker` (default queues `default calibration epias`, as in `deploy/compose.yaml`).
- Operator counts: queued, running, overdue (a requeued run counts a lag after its requeue), interrupted and failed runs in `orchestration/delivery_health.py` (flow `delivery-health-check`).

## Sequence

```mermaid
sequenceDiagram
    actor A as Workspace admin
    participant V as CalibrationsView or command
    participant O as request_calibration
    participant P as preparation
    participant DB as PostgreSQL
    participant D as Dispatcher
    participant Q as RabbitMQ
    participant W as run_calibration
    alt manual request
        A->>V: POST configuration_id, start_date, end_date
        V->>O: after route policy, throttle, scope and body checks
        O->>DB: BEGIN, lock tenant, region, plant
        alt no or stale configuration, invalid window, other open run
            O-->>V: DomainError or ValidationError
            V-->>A: 400
        else same open window
            V-->>A: 202 with the existing pending or running run
        else accepted
            O->>DB: insert pending run pinning watermark, snapshots, incidents, fingerprint, and event calibration_requested
            V-->>A: 202 pending run
        end
    else new evidence
        P->>DB: calibration_preparation_due_at in the writer's transaction
        P->>DB: after commit, lock tenant, region, plant, matched days in 60-day pool, fingerprint
        opt no duplicate and no open run
            P->>DB: insert pending run, calibration_scheduled
        end
    end
    D->>P: prepare due plants and due requests
    D->>DB: oldest 100 pending or lease-expired run ids
    D->>Q: send each run id, every tick
    Q->>W: deliver run id
    W->>DB: lock tenant, region, plant, run
    alt run unknown, terminal or under a live lease
        Note over W: returns without writing
    else configuration, binding, source or incidents changed
        W->>DB: superseded, calibration_completed, follow-up
    else three attempts used or cutoff over one lease ahead
        W->>DB: failed, calibration_completed, follow-up
    else cutoff ahead by less than one lease
        Note over W: returns, the run waits
    else claimable
        W->>DB: running, attempts plus 1, lease 5 min
        W->>DB: build pinned dataset without locks
        W->>W: fit_calibration
        alt ValueError, ArithmeticError, TypeError or KeyError
            W->>DB: pending again, or failed after 3 attempts with follow-up
        else lease lost or expired
            W->>DB: lock and recheck, no write
        else publish
            W->>DB: lock records and provider account, recheck
            W->>DB: status, factor, result, manifest, digest, calibration_completed
            W->>DB: promotion in a savepoint, then a preparation request
        end
    end
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `plants_calibrationrun` | R/W | Pending row pins window, `cutoff_at`, `observation_id_cutoff`, production and reference snapshot ids, `incident_revision_ids`, `input_sha256`, `comparison_activation` and `available_at` (when it starts waiting); worker writes lease, `attempts`, `status`, `assessment`, `factor`, `result`, `dataset_manifest`, `dataset_sha256`, `last_error`, `completed_at`, and `available_at` again at each requeue. Rows older than `plants.0008_calibration_run_available_at` keep a null `available_at`, read as their creation, except a requeued pending run, which waits from that migration |
| `plants_plant` | R/W | `calibration_preparation_due_at` (the durable request); the due check of `calibration-automation` writes `next_calibration_check_at` in the same phase |
| `accounts_tenant`, `regions_region` | R | Row locks; `binding_is_current` reads region status, revision and approved binding |
| `accounts_membership`, `auth_user` | R | Administrator role for API, command and operation; `requested_by` of automatic runs |
| `plants_plantconfiguration`, `connections_sitebinding`, `connections_provideraccount` | R | Current configuration, timezone, capacities, account state; account row locked at publication |
| `plants_productionobservation` | R | Manual heads up to the watermark and cutoff |
| `metering_epiasconnection`, `metering_epiassnapshot`, `metering_epiascollectionjob` | R | Provider production and its identity |
| `forecasts_forecastsnapshot`, `forecasts_collectionjob`, `forecasts_historicalreferenceimport`, `forecasts_referencecapacitynormalization` | R | Archived estimated actuals pinned per day and their provenance |
| `incidents_incidentrevision` | R | Latest revisions overlapping the window, joined through `incidents_plantincident` |
| `plants_calibrationactivation` | R | Incumbent pinned at creation; automatic promotion writes here (flow `calibration-automation`) |
| `plants_plantevent` | W | `calibration_requested`, `calibration_scheduled`; `calibration_completed` for every ending (publication, claim, failure, supersede) with `status`, `reason` and `dataset_sha256`; promotion adds its own events |
| `forecasts_dispatcherstatus` | W | Outcome of the `calibration` phase per tick |

## Authorization

- View, in order: session authentication with CSRF (`csrf_failed`); `RoutePolicy` (`api/permissions.py`: active member, else `membership_required`; administrator, else `workspace_admin_required`); the `calibration` throttle (20 an hour per user); `ScopedView.scope` (404 for a region outside the tenant or in the trash, or a plant outside the region); only then the body.
- Operation: `tenant_membership(role=ADMIN, lock=True)` locks the tenant row and rechecks the role inside the `request_calibration` transaction. The command resolves `--username` and relies on this check alone.
- System: preparation and worker check no actor. Automatic runs record `requested_by` as the recorder of the latest observation or the EPİAŞ connector. The due check prepares only while the administrator who enabled automation is still an active admin, and promotion rechecks that under lock (flow `calibration-automation`).
- Database: partial unique `calibrationrun_plant_uniq` (one open run per plant); checks `calibrationrun_window_chk`, `calibrationrun_factor_chk`, `calibrationrun_status_chk`, `calibrationrun_lease_chk` (a lease only with `running`), `calibrationrun_completed_at_chk` (every terminal run has `completed_at`), `calibrationrun_assessment_chk`, `calibrationrun_last_error_chk`.
- The renderer projects the `reference_import` and `capacity_normalization` subtrees of a run's manifest to allowlists (`api/public.py`).

## Failure paths

| Condition | Result |
| --- | --- |
| Anonymous | 401 `not_authenticated` with `WWW-Authenticate: Session` |
| Missing CSRF | 403 `csrf_failed` |
| Non-member; viewer; admin role lost before the tenant lock | 403 `membership_required`; 403 `workspace_admin_required` |
| More than 20 requests an hour | 429 `throttled` with `Retry-After` |
| Region missing, foreign or in the trash, plant missing or foreign, also between the view check and the operation lock | 404 `not_found` |
| Body fails `CalibrationInput` (missing or unknown field, bad date, id below 1) | 400 `invalid_request` with field errors (an unknown field has a message only) |
| No configuration; configuration or binding not current | 400 `configuration_unavailable`; 400 `configuration_changed` |
| `configuration_id` not current; not 7 to 90 days or end not before local today | 400 `invalid_request` "The plant's technical details changed. Reload the page and try again."; "Choose a period of 7 to 90 days that ends before today." |
| Another pending or running run with a different window | 400 `invalid_request` "A calibration is already queued or being calculated." (same configuration and window: 202 with that run, whatever its open status) |
| Lock wait over 5 s (`lock_timeout`) | 503 `busy`, `Retry-After: 1` |
| Command refusal | `CommandError` "Calibration refused: <code>." for a domain refusal or "Calibration refused: <message>" for a validation one; no right on the plant: "User <name> may not change plant <id>."; lock timeout: "Workspace busy; retry."; `--run` ending with the run still open: "held by another worker or waits for its cutoff" |
| `prepare_due_calibrations` or `prepare_requested_calibrations` fails for a plant | Logged `calibration_due_check_failed` or `calibration_preparation_failed item=plant:<id>`; the plant backs off (next local day with skip `preparation_failed`, or one hour for a request); other plants and the id publication go on; the phase is stored as `items_failed:<n>` in `forecasts_dispatcherstatus` |
| `pending_calibration_ids` or `actor.send` raises | Phase logged `dispatch_phase_failed` and stored with the error type; other phases continue |
| Queue holds 1000 or more messages | Nothing is published this tick (`publication_skipped`); ids stay in the database |
| Duplicate delivery (run unknown, terminal or under a live lease); lease expired or taken over before publication | Nothing written; a lease lost at publication or failure logs `calibration_lease_lost run=<id>`; an expired `running` run stays eligible (rules) |
| Configuration, binding, source identity or the excluded outage periods in the window changed | `superseded` at claim or publication, event reason `configuration_changed`, `binding_changed`, `production_source_changed` or `outage_history_changed` |
| Three attempts already used when claimed, or `cutoff_at` more than one lease after worker time | `failed`, `attempt_limit` or `invalid_cutoff`; logged as `calibration_run_failed run=<id> reason=<code>` |
| `cutoff_at` after worker time by less than one lease | Run stays pending and is claimed once the cutoff has passed |
| Build, fit or publication raises `ValueError`, `ArithmeticError`, `TypeError`, `KeyError` | `calibration_attempt_failed run=<id> attempt=<n> error_type=<class> origin=<module>:<line>:<function>` is logged without the exception message; `pending` with `invalid_calibration_data`; `failed` on attempt 3 with the same follow-up |
| Promotion or preparation raises in the follow-up | The terminal status stays; a promotion failure is logged and recorded as skip `promotion_failed`; a preparation failure keeps the request, retried after one hour |
| Fewer than 7 matched days or too little training support; fit misses acceptance guards | `insufficient`; `rejected` with `result.reasons` |
| Lock timeout or deadlock in the claim (`_claim`) | The delivery ends normally (`job_claim_contended`, `worker-runtime`), nothing written; the run stays eligible (rules) |
| Other exception in the worker, a lock timeout after the claim included (outside the promotion handled above) | Actor raises, no Dramatiq retry; a pending run stays eligible, a claimed run once its lease expires (rules) |

## Rules and invariants

- Lock order is the plant's active enabling person, tenant, region, plant, run, then the provider account at publication only (rule in `calibration-automation`); `prepare_calibration` takes region and plant. Every writer of a run (creators, worker, bulk supersede, `incidents_changed`) holds the plant lock; creators check for an open run and the partial unique index backs it.
- Automatic preparation skips an open run. It also skips an equal run whose configuration and window coverage qualify, that used the same comparison activation or is itself in use, and that failed with `invalid_calibration_data`, failed less than a day ago, or ran under `POLICY_VERSION`. The input fingerprints must match, or the earlier run must have no fingerprint and its watermark must cover the new manual inputs. Fingerprints include the clipped, merged excluded outage periods. Both matches require the earlier run's excluded outage periods to be unchanged across its own window. The automatic window is the matched days inside 60 local days ending on the latest measured day before today. Manual requests take 7 to 90 completed local days and deduplicate only against an identical open window.
- A request is settled once preparation creates a run or the promotion of the latest ready run is decided (flow `calibration-automation`); a raising promotion keeps the request for a retry after one hour.
- A tracking plant is fitted under `tracking.DEFAULT_MODEL`, recorded in `result.transfer_model`, and compared only with an incumbent fitted under the same transfer model (otherwise as uncalibrated).
- Lease 5 minutes, at most 3 attempts counted at claim, including leases lost without an error. The dispatcher marks nothing as sent: pending and lease-expired runs of active plants stay eligible (`pending_calibration_ids`); duplicate deliveries end at claim.
- Dataset build and fitting run outside any transaction and call no provider. Each finished fit logs `calibration_fit_completed run=<id> seconds=<n>`. Publication adds elapsed lock wait to `now` and rechecks lease token, expiry, configuration, binding, source identity and excluded outage periods.
- Each terminal transition made by the worker (`_claim`, `_publish`, `_fail` on the last attempt) calls `_follow_up` in the same transaction: automatic promotion in a savepoint, then a preparation request that is attempted after commit.
- Configuration revisions (`_save_configuration`) and trashing (`_cancel_calibrations` in `src/pyracast/trash.py`) supersede open runs in bulk without follow-up. An outage period change supersedes open runs whose excluded periods changed and requests preparation. A fit compares against the calibration in use when its production identity and transfer model match the fit. Fitting policy is in `docs/IRRADIANCE.md`.

## Tests

- Operation and worker: `tests/test_plant_operations.py` (`test_calibration_request_bounds_dedup_and_validation`), `tests/test_calibration_lifecycle.py` (supersede reasons, attempt limit, cutoff wait, retry after a day, concurrent claim, command refusals), `tests/test_claim_contention.py` (a claim behind a held lock ends without claiming; a lock timeout after the claim still fails), `tests/test_calibration_requests.py` (durable requests, follow-up failures, promotion retries), `tests/test_calibration_preparation.py` (deduplication, 60-day pool, concurrent preparation), `tests/test_plant_training.py` (lease recovery, revalidation, bounded retries, concurrent delivery), `tests/test_calibration_invariants.py` (database checks), `tests/test_calibration_wait_migration.py` (`available_at` of older rows), `tests/test_training_window.py`, `tests/test_incident_calibration.py`, `tests/test_settlement_calibration.py`, `tests/test_provisional_calibration.py`, `tests/test_archived_actual_calibration.py`, `tests/test_reference_cohorts.py`, `tests/test_calibration_identity_recovery.py`, `tests/test_calibration_source_validation.py`.
- Runtime: `tests/test_calibration_runtime.py` (double dispatch completes once on a `StubBroker`; live RabbitMQ only with `PYRACAST_LIVE_QUEUE=1`), `tests/test_dispatch_isolation.py` (a failing plant is backed off, others published), `tests/test_dispatch_resilience.py`, `tests/test_trash_boundaries.py` (a plant of a trashed location prepares nothing, purged run id is ignored).
- Boundaries: `tests/test_route_policy.py` (roles and throttle of the POST), `tests/test_plant_api.py` (`test_calibration_pending_forecast_and_csrf`), `tests/test_workspace_authorization.py`, `tests/test_plant_commands.py`, `tests/test_error_contract.py` (codes). Playwright: `web/tests/calibrations.spec.ts` covers listing, requests and activation with a mocked API.
- Gaps: no HTTP test of the 400 messages of this POST; no test of a raising follow-up at a claim-time transition.
