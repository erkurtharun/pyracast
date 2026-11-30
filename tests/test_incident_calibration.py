from datetime import date, datetime, timedelta
from typing import Any, cast

import pytest
from django.contrib.auth.models import User
from django.db import transaction
from django.test import Client
from django.utils import timezone

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.plants import training
from pyracast.plants.activation import activate_calibration
from pyracast.plants.automation import automation_status, set_calibration_automation
from pyracast.plants.calibration_data import build_calibration_dataset
from pyracast.plants.calibration_runs import pin_inputs
from pyracast.plants.history import automatic_outlook, plant_outlook
from pyracast.plants.incident_policy import exclusions_changed
from pyracast.plants.measurements import select_measurements
from pyracast.plants.models import (
    CalibrationActivation,
    CalibrationRun,
    ForecastIssuance,
    Plant,
    PlantEvent,
    ProductionObservation,
)
from pyracast.plants.numerics import POLICY_VERSION, FitResult, fit_calibration
from pyracast.plants.operations import request_calibration, revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.plant_days import plant_days
from pyracast.plants.preparation import prepare_calibration
from tests.support.calibration_automation import evaluated_run
from tests.support.concurrency import paused_in
from tests.support.domain import NOW, System
from tests.support.incident_calibration import incident
from tests.support.plant_operations import (
    make_plant,
    publish_snapshot,
    ready_run,
    request_run,
    snapshot_for,
)
from tests.support.plant_training import actual_snapshot_for, history

pytestmark = pytest.mark.django_db(transaction=True)


def _scope(system: System, plant: Plant) -> tuple[User, int, int, int]:
    return system.member, system.tenant.pk, system.region.pk, plant.pk


def _edit(system: System, plant: Plant, outage: PlantIncident, **changes: object) -> PlantIncident:
    values = {
        "kind": outage.kind,
        "title": outage.title,
        "notes": outage.notes,
        "starts_at": outage.starts_at,
        "ends_at": outage.ends_at,
        "available_dc_mw": outage.available_dc_mw,
        "available_inverter_mw": outage.available_inverter_mw,
        "available_export_mw": outage.available_export_mw,
    }
    actor, tenant_id, region_id, plant_id = _scope(system, plant)
    return save_incident(
        actor,
        tenant_id,
        region_id,
        plant_id,
        incident_id=outage.pk,
        expected_revision=outage.revision,
        **(values | changes),
    )


def _training_night(system: System) -> datetime:
    start, _ = local_day_bounds(date(2026, 11, 4), system.binding.timezone)
    return start


def _reason(run: CalibrationRun) -> str:
    return str(
        PlantEvent.objects.get(
            action="calibration_completed", details__calibration_id=run.pk
        ).details["reason"]
    )


def _calibration_events(plant: Plant) -> list[int]:
    return list(
        PlantEvent.objects.filter(
            plant=plant,
            action__in=("calibration_completed", "calibration_scheduled"),
        )
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def _settled_calibration(
    system: System,
    plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    *,
    start_date: date | None = None,
) -> CalibrationRun:
    with transaction.atomic():
        history(system, plant)
        if start_date is None:
            run = prepare_calibration(plant.pk)
            assert run is not None
        else:
            assert plant.current_configuration_id is not None
            run = request_calibration(
                *_scope(system, plant),
                configuration_id=plant.current_configuration_id,
                start_date=start_date,
                end_date=date(2026, 11, 8),
            )
    assert training.run_calibration(run.pk, NOW)
    run.refresh_from_db()
    assert run.status == "ready"
    assert run.result["policy_version"] == POLICY_VERSION
    completed_at = run.completed_at
    assert completed_at is not None
    monkeypatch.setattr(timezone, "now", lambda: completed_at)
    activate_calibration(*_scope(system, plant), run.pk)
    return run


def test_an_unchanged_settled_calibration_does_not_prepare_another_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    run = _settled_calibration(system, plant, monkeypatch)

    assert prepare_calibration(plant.pk) is None
    assert CalibrationRun.objects.get(plant=plant).pk == run.pk


@pytest.mark.parametrize("empty_digest", [False, True], ids=["with-digest", "without-digest"])
def test_an_outage_before_the_first_meter_day_prepares_a_successor(
    monkeypatch: pytest.MonkeyPatch, empty_digest: bool
) -> None:
    system, plant = make_plant(monkeypatch)
    first_day = date(2026, 11, 1)
    start, end = local_day_bounds(first_day, system.binding.timezone)
    run = _settled_calibration(system, plant, monkeypatch, start_date=first_day)
    if empty_digest:
        run.input_sha256 = ""
        run.save(update_fields=("input_sha256",))
    assert not ProductionObservation.objects.filter(plant=plant, starts_at__lt=end).exists()
    assert prepare_calibration(plant.pk) is None

    incident(system, plant, start, start + timedelta(hours=1))

    assert exclusions_changed(run, timezone.now())
    successors = CalibrationRun.objects.filter(plant=plant).exclude(pk=run.pk)
    assert successors.count() == 1
    successor = successors.get()
    assert successor.status == "pending"
    assert successor.window_start == date(2026, 11, 2)


def test_a_run_without_a_digest_keeps_its_pinned_outage_before_the_first_meter_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    first_day = date(2026, 11, 1)
    start, end = local_day_bounds(first_day, system.binding.timezone)
    outage = incident(system, plant, start, start + timedelta(hours=1))
    with transaction.atomic():
        run = _settled_calibration(system, plant, monkeypatch, start_date=first_day)
        run.input_sha256 = ""
        run.save(update_fields=("input_sha256",))
        assert not ProductionObservation.objects.filter(plant=plant, starts_at__lt=end).exists()
        assert run.incident_revision_ids == [outage.revisions.get().pk]
        assert not exclusions_changed(run, timezone.now())

        assert prepare_calibration(plant.pk) is None

    assert CalibrationRun.objects.get(plant=plant).pk == run.pk


def test_changed_outage_evidence_blocks_a_candidate_and_automatic_promotion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    scope = _scope(system, plant)
    set_calibration_automation(*scope, enabled=True)
    run = evaluated_run(system, plant)
    start = _training_night(system)
    incident(system, plant, start, start + timedelta(hours=1))
    client = Client()
    client.force_login(system.member)
    url = f"/api/tenants/{scope[1]}/regions/{scope[2]}/plants/{scope[3]}/calibrations/{run.pk}/"

    refused = client.post(f"{url}activate/", {}, content_type="application/json")

    assert (refused.status_code, refused.json()["code"]) == (400, "outage_history_changed")
    assert client.get(url).json()["activation_blocker"] == "outage_history_changed"
    skip = PlantEvent.objects.get(plant=plant, action="calibration_automatic_skipped")
    assert (skip.details["calibration_id"], skip.details["reason"]) == (
        run.pk,
        "outage_history_changed",
    )
    assert not CalibrationActivation.objects.filter(plant=plant).exists()


def test_late_outage_supersedes_fit_preserves_meter_readings_and_cancel_restores_eligibility(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    history(system, plant)
    pending = request_run(system, plant)
    config = plant.current_configuration
    assert config is not None
    start, end = local_day_bounds(date(2026, 11, 4), system.binding.timezone)
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(seconds=10))
    outage = incident(
        system,
        plant,
        start + timedelta(hours=9, minutes=15),
        start + timedelta(hours=9, minutes=45),
    )
    pending.refresh_from_db()
    assert pending.status == "superseded"
    assert _reason(pending) == "outage_history_changed"
    diagnostic = CalibrationRun.objects.get(status="pending")
    assert diagnostic.pk != pending.pk
    assert diagnostic.incident_revision_ids == [outage.revisions.get().pk]
    assert training.run_calibration(diagnostic.pk, timezone.now())
    diagnostic.refresh_from_db()
    assert diagnostic.status == "insufficient"
    assert diagnostic.factor is None
    assert diagnostic.result["valid_days"] == 6
    assert diagnostic.result["included_day_dates"] == [
        f"2026-11-{day:02d}" for day in (2, 3, 5, 6, 7, 8)
    ]
    assert not CalibrationActivation.objects.exists()
    rows, _ = select_measurements(config, start, end, timezone.now())
    assert sum(row.quality == "outage" for row in rows) == 1
    assert not ProductionObservation.objects.exclude(quality="valid").exists()
    old_rows, _ = select_measurements(
        config, start, end, pending.cutoff_at, incident_revision_ids=[]
    )
    assert all(row.quality == "valid" for row in old_rows)
    assert exclusions_changed(pending, timezone.now())
    finish_incident(
        system.member,
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=outage.pk,
        expected_revision=1,
        cancel=True,
    )
    replacement = CalibrationRun.objects.get(status="pending")
    assert replacement.pk != pending.pk
    assert replacement.pk != diagnostic.pk
    assert replacement.incident_revision_ids == []
    assert training.run_calibration(replacement.pk, timezone.now())
    replacement.refresh_from_db()
    assert replacement.status == "ready"
    assert replacement.result["valid_days"] == 7
    assert replacement.result["included_day_dates"] == [f"2026-11-{day:02d}" for day in range(2, 9)]
    assert not ProductionObservation.objects.exclude(quality="valid").exists()
    assert not CalibrationActivation.objects.exists()


def test_outage_recorded_while_fitting_prevents_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    history(system, plant)
    run = request_run(system, plant)
    start, _ = local_day_bounds(date(2026, 11, 4), system.binding.timezone)

    def changed(*args: Any, **kwargs: Any) -> FitResult:
        monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(seconds=10))
        incident(system, plant, start + timedelta(hours=9), start + timedelta(hours=10))
        return fit_calibration(*args, **kwargs)

    monkeypatch.setattr(training, "fit_calibration", changed)
    assert not training.run_calibration(run.pk, NOW)
    run.refresh_from_db()
    assert run.status == "superseded"
    assert _reason(run) == "outage_history_changed"
    assert run.dataset_manifest == {}


def test_fit_pins_night_outage_and_ignores_changes_outside_its_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    history(system, plant)
    start, _ = local_day_bounds(date(2026, 11, 4), system.binding.timezone)
    night = incident(system, plant, start, start + timedelta(hours=1))
    run = request_run(system, plant)
    evidence_id = night.revisions.get().pk
    assert run.incident_revision_ids == [evidence_id]
    incident(system, plant, NOW - timedelta(minutes=1), None)
    run.refresh_from_db()
    assert run.status == "pending"
    assert not exclusions_changed(run, NOW)
    assert training.run_calibration(run.pk, NOW)
    run.refresh_from_db()
    assert run.status == "ready"
    assert run.dataset_manifest["incident_revision_ids"] == [evidence_id]
    assert run.dataset_manifest["incident_policy"] == "exclude-whole-overlapping-meter-interval-v1"
    assert run.result["selection"]["unmatched_days"] == []


def test_live_and_automatic_outlooks_keep_the_calibration_when_outage_evidence_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    scope = _scope(system, plant)
    with transaction.atomic():
        history(system, plant)
        ready = ready_run(system, plant)
        activate_calibration(*scope, ready.pk)
    assert not CalibrationRun.objects.filter(plant=plant, status="pending").exists()
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(days=1))
    target = date(2026, 11, 11)
    publish_snapshot(snapshot_for(system, target, collected_at=timezone.now()))
    original = plant_outlook(*scope, target_date=target, resolution_minutes=60)
    original_payload = cast(dict[str, Any], original["result"])
    assert original_payload["factor"] == 0.5
    start = _training_night(system)
    incident(system, plant, start, start + timedelta(hours=1))

    assert CalibrationRun.objects.get(plant=plant, status="pending").pk != ready.pk
    for outlook in (
        plant_outlook(*scope, target_date=target, resolution_minutes=60),
        automatic_outlook(plant, target, 60, timezone.now()),
    ):
        normal = cast(dict[str, Any], outlook["result"])
        assert normal["factor"] == 0.5
        assert outlook["calibration_id"] == ready.pk
        assert normal["energy_mwh"] == original_payload["energy_mwh"]
        assert "calibration_evidence_changed" in normal["quality_flags"]
        assert "uncalibrated" not in normal["quality_flags"]
    day = next(day for day in plant_days(*scope).forecast if day.date == target)
    assert day.total_mwh is not None
    assert day.total_mwh == original_payload["daylight"]["energy_mwh"]


def test_the_calibration_in_use_reports_changed_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    run = ready_run(system, plant)
    activate_calibration(*_scope(system, plant), run.pk)
    start = _training_night(system)
    incident(system, plant, start, start + timedelta(hours=1))
    plant.refresh_from_db()

    current = automation_status(plant)["current_calibration"]
    assert current["effective"] is True
    assert current["evidence_changed"] is True
    viewer = User.objects.create_user(username="viewer")
    Membership.objects.create(user=viewer, tenant=system.tenant, role=WorkspaceRole.VIEWER)
    client = Client()
    client.force_login(viewer)
    url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}"
        f"/plants/{plant.pk}/calibration/automation/"
    )
    response = client.get(url)
    assert response.status_code == 200
    reported = response.json()["current_calibration"]
    assert reported["effective"] is True
    assert reported["evidence_changed"] is True


def test_replacing_the_calibration_clears_the_changed_evidence_notice_and_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    scope = _scope(system, plant)
    activate_calibration(*scope, ready_run(system, plant).pk)
    target = date(2026, 11, 10)
    publish_snapshot(snapshot_for(system, target, collected_at=NOW))
    start = _training_night(system)
    incident(system, plant, start, start + timedelta(hours=1))
    previous = plant_outlook(*scope, target_date=target, resolution_minutes=60)
    assert (
        "calibration_evidence_changed" in cast(dict[str, Any], previous["result"])["quality_flags"]
    )

    successor = ready_run(system, plant)
    activate_calibration(*scope, successor.pk)

    current = automation_status(plant)["current_calibration"]
    assert current["effective"] is True
    assert current["evidence_changed"] is False
    outlook = plant_outlook(*scope, target_date=target, resolution_minutes=60)
    assert outlook["calibration_id"] == successor.pk
    assert (
        "calibration_evidence_changed"
        not in cast(dict[str, Any], outlook["result"])["quality_flags"]
    )


def test_the_calibration_in_use_can_be_chosen_again_after_its_evidence_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    scope = _scope(system, plant)
    run = ready_run(system, plant)
    activation = activate_calibration(*scope, run.pk)
    start = _training_night(system)
    incident(system, plant, start, start + timedelta(hours=1))
    client = Client()
    client.force_login(system.member)
    url = f"/api/tenants/{scope[1]}/regions/{scope[2]}/plants/{scope[3]}/calibrations/{run.pk}/"

    assert client.get(url).json()["activation_blocker"] is None
    assert activate_calibration(*scope, run.pk).pk == activation.pk


def test_a_successor_compares_against_the_factor_still_in_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    with transaction.atomic():
        history(system, plant)
        run = ready_run(system, plant)
        activate_calibration(*_scope(system, plant), run.pk)
    start = _training_night(system)
    incident(system, plant, start, start + timedelta(hours=1))
    successor = CalibrationRun.objects.get(plant=plant, status="pending")

    assert build_calibration_dataset(successor, successor.configuration).incumbent_factor == 0.5


def test_past_satellite_data_keeps_the_calibration_after_outage_evidence_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    run = ready_run(system, plant)
    run.result["training_day_dates"] = ["2026-11-02"]
    run.save(update_fields=("result",))
    scope = _scope(system, plant)
    activate_calibration(*scope, run.pk)
    target = date(2026, 11, 5)
    actual_snapshot_for(system, target)
    original = plant_outlook(*scope, target_date=target, resolution_minutes=60, source="satellite")
    assert original["calibration_id"] == run.pk
    start = _training_night(system)
    incident(system, plant, start, start + timedelta(hours=1))

    outlook = plant_outlook(*scope, target_date=target, resolution_minutes=60, source="satellite")
    assert outlook["calibration_id"] == run.pk
    assert cast(dict[str, Any], outlook["result"])["factor"] == 0.5


def test_an_issuance_keeps_its_payload_and_scenario_after_later_outage_edits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    ready = ready_run(system, plant)
    scope = _scope(system, plant)
    activate_calibration(*scope, ready.pk)
    target = date(2026, 11, 10)
    outage = incident(system, plant, NOW - timedelta(hours=1), None)
    source = publish_snapshot(snapshot_for(system, target, collected_at=NOW))
    archived = plant_outlook(
        *scope, target_date=target, resolution_minutes=60, forecast_id=source.pk
    )
    saved = ForecastIssuance.objects.get()
    assert saved.outage_scenarios["60"] is not None
    frozen = ForecastIssuance.objects.values().get(pk=saved.pk)
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(days=2))
    finish_incident(
        *scope, incident_id=outage.pk, expected_revision=1, ends_at=NOW + timedelta(hours=1)
    )
    start = _training_night(system)
    incident(system, plant, start, start + timedelta(hours=1))
    assert exclusions_changed(ready, timezone.now())

    past = plant_outlook(*scope, target_date=target, resolution_minutes=60)
    past_payload = cast(dict[str, Any], past["result"])
    assert past_payload["factor"] == 0.5
    assert past["calibration_id"] == ready.pk
    assert "calibration_evidence_changed" not in past_payload["quality_flags"]
    assert past_payload == archived["result"]
    assert past["outage_scenario"] == archived["outage_scenario"]
    assert ForecastIssuance.objects.values().get(pk=saved.pk) == frozen


def test_pinned_outage_replay_keeps_the_original_meter_interval_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    history(system, plant)
    start = _training_night(system)
    outage = incident(system, plant, start, start + timedelta(hours=1))
    run = request_run(system, plant)
    configuration = run.configuration
    end = start + timedelta(days=1)
    original, _ = select_measurements(configuration, start, end, NOW)
    assert sum(row.quality == "outage" for row in original) == 1
    finish_incident(*_scope(system, plant), incident_id=outage.pk, expected_revision=1, cancel=True)

    current, _ = select_measurements(configuration, start, end, NOW)
    replayed, _ = select_measurements(
        configuration, start, end, run.cutoff_at, incident_revision_ids=run.incident_revision_ids
    )
    assert all(row.quality == "valid" for row in current)
    assert replayed == original


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"title": "Updated title"}, id="title"),
        pytest.param({"notes": "Updated notes"}, id="notes"),
        pytest.param({"kind": "grid"}, id="kind"),
        pytest.param({"available_dc_mw": 70}, id="capacity"),
    ],
)
def test_editing_outage_details_keeps_the_open_run_and_the_factor_in_use(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, object]
) -> None:
    system, plant = make_plant(monkeypatch)
    start = _training_night(system)
    outage = incident(system, plant, start, start + timedelta(hours=1))
    ready = _settled_calibration(system, plant, monkeypatch)
    pending = request_run(system, plant)
    target = date(2026, 11, 10)
    publish_snapshot(snapshot_for(system, target, collected_at=NOW))
    scope = _scope(system, plant)
    previous = plant_outlook(*scope, target_date=target, resolution_minutes=60)
    events = _calibration_events(plant)

    updated = _edit(system, plant, outage, **changes)

    assert updated.revision == 2
    pending.refresh_from_db()
    assert pending.status == "pending"
    assert CalibrationRun.objects.filter(plant=plant).count() == 2
    assert _calibration_events(plant) == events
    outlook = plant_outlook(*scope, target_date=target, resolution_minutes=60)
    assert outlook["calibration_id"] == ready.pk
    assert outlook["result"] == previous["result"]


@pytest.mark.parametrize("empty_digest", [False, True])
def test_editing_an_outage_title_does_not_duplicate_a_settled_run(
    monkeypatch: pytest.MonkeyPatch, empty_digest: bool
) -> None:
    system, plant = make_plant(monkeypatch)
    start = _training_night(system)
    outage = incident(system, plant, start, start + timedelta(hours=1))
    ready = _settled_calibration(system, plant, monkeypatch)
    if empty_digest:
        ready.input_sha256 = ""
        ready.save(update_fields=("input_sha256",))
    events = _calibration_events(plant)
    assert prepare_calibration(plant.pk) is None

    _edit(system, plant, outage, title="Updated title")

    assert prepare_calibration(plant.pk) is None
    assert CalibrationRun.objects.get(plant=plant).pk == ready.pk
    assert _calibration_events(plant) == events


def test_an_outage_title_edit_leaves_a_ready_candidate_activatable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    start = _training_night(system)
    outage = incident(system, plant, start, start + timedelta(hours=1))
    run = ready_run(system, plant)

    _edit(system, plant, outage, title="Updated title")

    assert activate_calibration(*_scope(system, plant), run.pk).calibration_id == run.pk


def test_ending_an_outage_after_the_calibration_window_does_not_prepare_a_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    _, end = local_day_bounds(date(2026, 11, 8), system.binding.timezone)
    outage = incident(system, plant, end - timedelta(hours=1), None)
    ready = _settled_calibration(system, plant, monkeypatch)
    assert ready.window_end == date(2026, 11, 8)
    pending = request_run(system, plant)
    assert pending.window_end == ready.window_end
    events = _calibration_events(plant)

    finish_incident(
        *_scope(system, plant),
        incident_id=outage.pk,
        expected_revision=1,
        ends_at=end + timedelta(hours=1),
    )

    pending.refresh_from_db()
    assert pending.status == "pending"
    assert CalibrationRun.objects.filter(plant=plant).count() == 2
    current = automation_status(plant)["current_calibration"]
    assert current["calibration_id"] == ready.pk
    assert current["evidence_changed"] is False
    assert _calibration_events(plant) == events


def test_the_fingerprint_tracks_outage_periods_across_revisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    history(system, plant)
    configuration = plant.current_configuration
    assert configuration is not None
    start = _training_night(system)
    outage = incident(system, plant, start, start + timedelta(minutes=20))
    watermark = ProductionObservation.objects.latest("pk").pk

    before = pin_inputs(configuration, date(2026, 11, 2), date(2026, 11, 8), NOW, watermark)
    updated = _edit(system, plant, outage, title="Updated title")
    renamed = pin_inputs(configuration, date(2026, 11, 2), date(2026, 11, 8), NOW, watermark)
    _edit(system, plant, updated, ends_at=start + timedelta(minutes=40))
    moved = pin_inputs(configuration, date(2026, 11, 2), date(2026, 11, 8), NOW, watermark)

    assert before.incident_revision_ids != renamed.incident_revision_ids
    assert before.input_sha256 == renamed.input_sha256
    assert moved.input_sha256 != renamed.input_sha256


def test_an_outage_write_waits_for_fit_publication_and_prepares_one_successor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    history(system, plant)
    run = request_run(system, plant)
    start = _training_night(system)

    published, outage = paused_in(
        monkeypatch,
        training,
        "_holds_lease",
        lambda: training.run_calibration(run.pk, NOW),
        lambda: incident(system, plant, start, start + timedelta(hours=1)),
        require_blocking=True,
    )

    run.refresh_from_db()
    assert published
    assert run.status == "ready"
    successor = CalibrationRun.objects.exclude(pk=run.pk).get(plant=plant)
    assert successor.status == "pending"
    assert successor.incident_revision_ids == [outage.revisions.get().pk]


@pytest.mark.parametrize("change_period", [False, True], ids=["title", "period"])
def test_a_fit_waits_for_the_outage_revision_before_checking_its_evidence(
    monkeypatch: pytest.MonkeyPatch, change_period: bool
) -> None:
    system, plant = make_plant(monkeypatch)
    history(system, plant)
    start = _training_night(system)
    outage = incident(system, plant, start, start + timedelta(hours=1))
    run = request_run(system, plant)
    changes = (
        {"ends_at": start + timedelta(hours=2)} if change_period else {"title": "Updated title"}
    )

    revised, published = paused_in(
        monkeypatch,
        IncidentRevision.objects,
        "create",
        lambda: _edit(system, plant, outage, **changes),
        lambda: training.run_calibration(run.pk, NOW),
        after=True,
        require_blocking=True,
    )

    assert revised.revision == 2
    run.refresh_from_db()
    if change_period:
        assert run.status == "superseded"
        assert _reason(run) == "outage_history_changed"
        assert not published
    else:
        assert run.status == "ready"
        assert published


def test_outlook_shows_partial_outage_then_single_forecast_after_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    day = date(2026, 11, 9)
    start, _ = local_day_bounds(day, system.binding.timezone)
    publish_snapshot(snapshot_for(system, day))
    scope = (system.member, system.tenant.pk, system.region.pk, plant.pk)
    outage = incident(system, plant, start + timedelta(hours=9, minutes=15), None)
    outlook = plant_outlook(*scope, target_date=day, resolution_minutes=60)
    scenario = cast(dict[str, Any], outlook["outage_scenario"])
    assert scenario["status"] == "estimated"
    assert scenario["result"]["intervals"][9]["mean_power_mw"] == 32.5
    assert scenario["result"]["intervals"][10]["mean_power_mw"] == 26
    finish_incident(
        *scope,
        incident_id=outage.pk,
        expected_revision=1,
        ends_at=start + timedelta(hours=10, minutes=15),
    )
    assert plant_outlook(*scope, target_date=day, resolution_minutes=60)["outage_scenario"] is None
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(days=1))
    actual_snapshot_for(system, day)
    retrospective = plant_outlook(
        *scope, target_date=day, resolution_minutes=60, source="satellite"
    )
    assert cast(dict[str, Any], retrospective["outage_scenario"])["result"]["energy_mwh"] == 1222


def test_unknown_or_changed_configuration_never_invents_affected_power(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    day = date(2026, 11, 10)
    publish_snapshot(snapshot_for(system, day, collected_at=NOW))
    scope = (system.member, system.tenant.pk, system.region.pk, plant.pk)
    incident(system, plant, NOW - timedelta(hours=1), None, available_dc_mw=None)
    unknown = plant_outlook(*scope, target_date=day, resolution_minutes=30)
    scenario = cast(dict[str, Any], unknown["outage_scenario"])
    assert scenario["status"] == "unknown_impact"
    assert scenario["result"]["energy_mwh"] is None
    assert scenario["result"]["intervals"][20]["mean_power_mw"] is None
    revise_plant(*scope, PlantParameters(name="Rebuilt", dc_capacity_mw=100, export_limit_mw=80))
    changed = plant_outlook(*scope, target_date=day, resolution_minutes=30)
    assert (
        "outage_configuration_changed"
        in cast(dict[str, Any], changed["outage_scenario"])["result"]["quality_flags"]
    )
