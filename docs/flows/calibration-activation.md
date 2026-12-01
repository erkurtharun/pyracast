# Select a calibration or restore the baseline

A platform administrator runs `activate_calibration --username U --plant-id P --calibration-id C`
to use a ready run or passes `--baseline` to restore factor 1. Activation enables automation.
Restoring the baseline disables it. The command prints the activation id and the calibration id or
`baseline`.

- `operator_scope` resolves the user and active plant. `activate_calibration` and
  `reset_calibration` require an active staff superuser before locking the tenant, region and
  plant in that order. Activation then locks the selected run scoped to that plant.
- `activation_blocker` supplies the same policy for manual selection and automatic promotion.
  It checks the current configuration, unchanged production identity and outage periods,
  unchanged incumbent, and a finite positive fit from the current policy and held-out evidence.
  Selecting a run already in use returns the existing activation. An obsolete run asks the
  operator to calculate a new calibration. The command reports blockers by code and a held
  workspace lock as a retryable refusal.
- `record_activation` appends a `CalibrationActivation` and a corresponding `PlantEvent`
  when the selection changes. Existing forecast issuances retain their factor. Background
  forecast and actuals composition read the selection for the matching configuration.
- See [automatic promotion](calibration-automation.md) and the
  [calculation contract](../IRRADIANCE.md) for the fit and evaluation rules.

## Tests

`tests/test_calibration_ownership.py` and `tests/test_plant_commands.py` cover operator access
and command results. `tests/test_calibration_activation_policy.py`, `tests/test_refusal_answers.py`,
`tests/test_plant_operations.py`, `tests/test_incident_calibration.py` and
`tests/test_settlement_calibration.py` cover blockers, concurrency and preserved selections.
