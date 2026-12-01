# Schedule and promote calibration in the background

A platform administrator runs `calibration_automation --username U --plant-id P (--on | --off)`.
The command prints the resulting setting. Enabling requires a current configuration, stores the
operator for the audit trail and schedules the next check at the start of the next local day.
It tries the latest ready candidate immediately when it is not already in use and no run is open.
It also records a preparation request. Disabling clears the schedule and recorded operator and
keeps the current activation.

## Background work

- On each dispatcher cycle, `prepare_due_calibrations` selects enabled, due plants with active
  regions. It locks the tenant, region and plant, rechecks the slot and prepares a run from matched
  measurements. Missed days collapse into one check. Concurrent scans advance each slot once.
- `prepare_requested_calibrations` handles durable requests left after evidence changes or a
  terminal run. It takes the same locks and tries an undecided ready candidate if no run is
  created. The dispatcher also sends pending and lease-expired runs to the worker.
- The worker locks tenant, region, plant and run in that order. Publication then locks the
  provider account. The promotion check uses the flag under the plant lock. The account recorded
  as enabler is audit data. Technical revisions and workspace administrator changes preserve the
  flag, enabler and next slot.
- `activation_blocker` checks the run against the current configuration, production identity,
  outages and incumbent. Automatic promotion also needs an evaluated fit, at least 30 valid
  days, seven distinct holdout dates and eligible current-source evidence. The latest holdout
  date may be at most seven days old and the earliest at most fourteen. With a calibrated
  incumbent, all seven days must be newer than its holdout and suspected derating blocks
  promotion except for identity recovery. Both interval and daily MAE must improve by at least
  one percent.
- A promotion appends an activation and `calibration_automatically_activated` with no actor.
  Refusals while enabled record `calibration_automatic_skipped` with the reason. A promotion
  error rolls back its savepoint and records `promotion_failed`. Preparation retries after an
  hour and stops retrying that candidate after three such failures. A failed daily check defers
  that plant to its next local day and records `preparation_failed` while automation is enabled.

The state writer records changes with cause `toggle`, `manual_activation` or `reset`. An unchanged
setting and actor add no state-change event. The command and [manual selection](calibration-activation.md)
use platform administrator authorization before taking any row lock.

## Tests

`tests/test_calibration_automation.py` covers the schedule, promotion gates, concurrent daily scans
and stopping a ready worker from promoting after the switch is off.
`tests/test_calibration_requests.py` and `tests/test_dispatch_isolation.py` cover failure and retry.
`tests/test_calibration_ownership.py` and `tests/test_plant_commands.py` cover operator access.
