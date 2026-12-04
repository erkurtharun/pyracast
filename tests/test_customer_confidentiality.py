import json
from collections.abc import Iterator
from datetime import UTC, timedelta
from io import BytesIO, StringIO
from typing import Any

import pytest
from django.core.management import call_command
from django.test import Client
from django.urls import URLPattern, URLResolver, get_resolver
from django.utils import timezone
from openpyxl import load_workbook

from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.connections.secrets import encrypt_secret
from pyracast.forecasts.models import (
    CollectionJob,
    ForecastResult,
    ForecastSnapshot,
    RequestAttempt,
)
from pyracast.irradiance import local_day_bounds
from pyracast.plants.models import CalibrationRun
from pyracast.plants.production_changes import ProductionChange, change_production
from tests.support.change_request_boundaries import make_request_case, production_request
from tests.support.domain import NOW, make_system
from tests.support.provisional_measurements import DAY

CUSTOMER_FIELDS = {
    "absolute_error_reduction_mwh",
    "actual_energy_mwh",
    "actual_mwh",
    "action",
    "added",
    "address",
    "address_roles",
    "addresses",
    "affected",
    "affected_mwh",
    "aggregated",
    "algorithm_version",
    "applied_observation_id",
    "applied_revision_id",
    "archived_days",
    "as_of",
    "attention",
    "automatic",
    "availability",
    "available_at",
    "available_count",
    "available_dc_mw",
    "available_end_date",
    "available_export_mw",
    "available_inverter_mw",
    "available_start_date",
    "base_revision",
    "baseline_energy_mwh",
    "baseline_source_kind",
    "before",
    "can_admin",
    "can_edit",
    "can_propose",
    "can_propose_revert",
    "restore_blocker",
    "can_revert",
    "can_review",
    "can_withdraw",
    "candidate_id",
    "changes",
    "closed_at",
    "code",
    "collected_at",
    "compared_hours",
    "comparison_end",
    "comparison_start",
    "complete",
    "complete_through",
    "configuration",
    "configuration_id",
    "configuration_revision",
    "confirm_implausible",
    "conflict",
    "connected",
    "content_sha256",
    "corrected",
    "count",
    "coverage_fraction",
    "coverage_seconds",
    "created",
    "created_at",
    "csrf_token",
    "current",
    "current_configuration",
    "current_energy_mwh",
    "currency",
    "daily_bias_mwh",
    "daily_energy_difference_ratio",
    "daily_mae_mwh",
    "daily_reminder_limit",
    "data_status",
    "date",
    "daylight",
    "daylight_only",
    "daylight_policy",
    "daylight_status",
    "daylight_windows",
    "days",
    "dc_capacity_mw",
    "decision_at",
    "decision_reason",
    "declared_configuration_id",
    "deleted_at",
    "deliveries",
    "disclosure",
    "disconnected_at",
    "delivery_status",
    "duration_seconds",
    "edit_blocked_reason",
    "edit_unavailable_reason",
    "effective",
    "eic",
    "eligible",
    "email",
    "enabled",
    "end",
    "end_date",
    "ends_at",
    "energy",
    "energy_mwh",
    "error_mwh",
    "evaluated_at",
    "evidence_end",
    "evidence_start",
    "existing",
    "expected_lower_mwh",
    "expected_mwh",
    "expected_revision",
    "expected_revision_id",
    "expires_at",
    "export_limit_mw",
    "failed_days",
    "fetched_at",
    "fields",
    "file_name",
    "file_sha256",
    "financial_scenario",
    "first_settlement_date",
    "forecast",
    "forecast_absolute_error_mwh",
    "forecast_calculated_at",
    "forecast_complete",
    "forecast_configuration_assumed",
    "forecast_energy_mwh",
    "forecast_hourly_mae_mwh",
    "forecast_id",
    "forecast_issued_at",
    "forecast_slot_at",
    "forecast_status",
    "forecast_time",
    "forecast_times",
    "former_member",
    "freshness",
    "has_usable_password",
    "health",
    "hidden_by_departure",
    "hide_recipients",
    "historical_assumed_days",
    "historical_forecast_days",
    "hours",
    "hourly_mae_mwh",
    "id",
    "idempotency_key",
    "idle_seconds",
    "ids",
    "incident",
    "incident_action",
    "incident_id",
    "incident_revision_ids",
    "incident_title",
    "incidents",
    "incompatible_plan_days",
    "include_workspace_members",
    "input_coverage_fraction",
    "input_coverage_seconds",
    "intervals",
    "inverter_capacity_mw",
    "invitation_id",
    "invitations",
    "inviter",
    "is_reverted",
    "issue",
    "issued_at",
    "item_count",
    "kind",
    "language",
    "language_preference",
    "last_delivery",
    "last_error",
    "last_settlement_date",
    "last_success_at",
    "last_usable_at",
    "late",
    "latitude",
    "limit_mw",
    "live_forecast_days",
    "longitude",
    "marked",
    "matched_actual_energy_mwh",
    "matched_days",
    "matched_forecast_energy_mwh",
    "matched_hours",
    "matched_planned_energy_mwh",
    "mean_power_mw",
    "measured_energy_mwh",
    "measurement_basis",
    "measurement_basis_matches",
    "member_roles",
    "members",
    "memberships",
    "message",
    "meter_sources",
    "mfa_required",
    "missing_count",
    "mode",
    "morning_update",
    "mounting_type",
    "mwh",
    "name",
    "native_intervals",
    "new_energy_mwh",
    "next",
    "notes",
    "observation",
    "observations",
    "observed_through",
    "options",
    "origin",
    "outage_scenario",
    "page",
    "parameters",
    "parameters_revision",
    "partial",
    "partial_energy_mwh",
    "pending_jobs",
    "pending_request_id",
    "pending_review_count",
    "period_end",
    "period_start",
    "placement",
    "plan_absolute_error_mwh",
    "plan_comparison",
    "comparison_cutoff_at",
    "plan_cost",
    "plan_hourly_mae_mwh",
    "plan_mode",
    "plan_source",
    "planned_energy_mwh",
    "planned_hours",
    "plans",
    "plans_enriched",
    "plans_recorded",
    "plans_unchanged",
    "plant",
    "plant_id",
    "plant_name",
    "plants_at_recipient_limit",
    "predicted_energy_mwh",
    "preview",
    "previous",
    "previous_configuration_observations",
    "priced_hours",
    "priority",
    "processed_through",
    "production",
    "production_items",
    "proposal_unavailable_reason",
    "proposed",
    "proposed_by",
    "provider_intervals",
    "provider_originals",
    "provider_plant_id",
    "provisional",
    "provisional_hours",
    "provisional_production",
    "purge_after",
    "pyracast_cost",
    "quality",
    "quality_flags",
    "reason",
    "recheck_requested_at",
    "recipient_count",
    "recipient_limit",
    "recipient_limit_exceeded",
    "recipient_roles",
    "recipients",
    "recorded_by_id",
    "recorded_count",
    "reference_source",
    "region_id",
    "relative_error",
    "reminder",
    "request_id",
    "requested_days",
    "resolution_minutes",
    "result",
    "results",
    "retrospective",
    "retrieved_at",
    "retry_after",
    "review_fingerprint",
    "review_reason",
    "review_status",
    "reviewed_at",
    "reviewed_by",
    "revision",
    "revision_id",
    "role",
    "rows",
    "rule",
    "savings",
    "scheduled_for",
    "scope",
    "selection",
    "selection_mode",
    "sent_at",
    "session_tag",
    "settlement_plant_id",
    "severity",
    "shortfall_cost_per_mwh",
    "slot_at",
    "slot_scope",
    "snapshot_id",
    "source",
    "source_age_seconds",
    "source_kind",
    "source_version",
    "stale",
    "stale_reason",
    "start",
    "start_date",
    "starts_at",
    "state",
    "status",
    "sunrise",
    "sunset",
    "supersedes_id",
    "surplus_cost_per_mwh",
    "surface_azimuth_degrees",
    "surface_tilt_degrees",
    "target_date",
    "tenant_id",
    "times",
    "timezone",
    "title",
    "today",
    "token",
    "total_mwh",
    "unavailable_reason",
    "unit",
    "unread",
    "unread_outcome_count",
    "updated_at",
    "user",
    "user_id",
    "username",
    "valid_coverage_seconds",
    "values",
    "warnings",
    "windows",
    "workspace",
    "workspace_member_count",
    "workspace_recipients",
}
PRIVATE_VALUES = (
    "private-account-k05",
    "private-site-k05",
    "private-authorization-k05",
    "private-key-k05",
    "private-upload-k05",
    "private-file-label-k05",
    "private-reference-k05",
)
PRIVATE_KEYS = {
    "api_key",
    "authorization_reference",
    "authorized_by_id",
    "encrypted_api_key",
    "external_account_id",
    "file_metadata",
    "provider_account_id",
    "raw_payload",
    "raw_payload_capacity_kw",
    "site_id",
    "source_binding_id",
    "source_name",
    "source_reference",
}
QUERIES = {
    "api/tenants/<int:tenant_id>/regions/<int:region_id>/plants/<int:plant_id>/forecast/": (
        "?date={day}"
    ),
}
COMPARISON_EXPORT_ROUTE = (
    "api/tenants/<int:tenant_id>/regions/<int:region_id>/plants/<int:plant_id>/performance/export/"
)


def _schema_fields(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        yield from node.get("properties", {})
        for value in node.values():
            yield from _schema_fields(value)
    elif isinstance(node, list):
        for value in node:
            yield from _schema_fields(value)


def _keys(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            yield str(key)
            yield from _keys(value)
    elif isinstance(node, list):
        for value in node:
            yield from _keys(value)


def _get_routes(patterns: list[URLPattern | URLResolver], prefix: str = "") -> Iterator[str]:
    for pattern in patterns:
        route = prefix + str(pattern.pattern)
        if isinstance(pattern, URLResolver):
            yield from _get_routes(pattern.url_patterns, route)
        elif route.startswith(("api/session/", "api/tenants/")) and hasattr(
            getattr(pattern.callback, "cls", None), "get"
        ):
            yield route


def test_customer_schema_fields_are_an_allowlist() -> None:
    output = StringIO()
    call_command("spectacular", format="openapi-json", stdout=output)
    schema = json.loads(output.getvalue())
    fields = set(_schema_fields(schema["components"]))
    for operations in schema["paths"].values():
        for operation in operations.values():
            fields.update(parameter["name"] for parameter in operation.get("parameters", ()))
    assert fields == CUSTOMER_FIELDS
    assert "solcast" not in json.dumps(schema).casefold()


def _stored_reference_manifest(binding_id: int, administrator_id: int) -> dict[str, Any]:
    return {
        "snapshot_id": 71,
        "binding_id": binding_id,
        "source_kind": "estimated_actuals",
        "source_product": "historical_rooftop_pv",
        "capacity_normalization": _stored_normalization(administrator_id),
        "reference_import": {
            "id": 7,
            "sha256": "b" * 64,
            "source_name": "private-upload-k05.json",
            "imported_at": NOW.isoformat(),
            "source_settings": {
                "product": "historical_rooftop_pv",
                "settings_matched": True,
                "unit": "kW",
                "timestamp_convention": "period_end",
                "period": "PT30M",
                "source_reference": "private-reference-k05",
                "upload_provenance": {
                    "transport": "json",
                    "file_metadata": {"site_label": "private-file-label-k05"},
                    "file_verified_fields": ["capacity"],
                    "operator_declared_fields": ["azimuth"],
                    "warnings": ["timezone_assumed"],
                    "binding_id": binding_id,
                },
            },
        },
    }


def _stored_normalization(administrator_id: int) -> dict[str, Any]:
    return {
        "id": 3,
        "policy": "capacity-ratio-v1",
        "source_snapshot_id": 11,
        "source_binding_id": 12,
        "source_capacity_kw": 1.0,
        "source_available_at": None,
        "target_capacity_kw": 2.0,
        "factor": 2.0,
        "authorized_by_id": administrator_id,
        "authorization_reference": "private-authorization-k05",
        "normalized_at": NOW.isoformat(),
        "raw_payload_capacity_kw": 1.0,
    }


@pytest.mark.django_db(transaction=True)
def test_every_customer_get_keeps_provider_internals_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    system, plant = case.system, case.plant
    request = production_request(case)
    ProviderAccount.objects.filter(pk=system.account.pk).update(
        provider="solcast",
        external_account_id="private-account-k05",
        authorization_reference="private-authorization-k05",
        encrypted_api_key=encrypt_secret("private-key-k05"),
    )
    SiteBinding.objects.filter(pk=system.binding.pk).update(site_id="private-site-k05")
    job = CollectionJob.objects.filter(binding=system.binding).earliest("pk")
    snapshot = ForecastSnapshot.objects.create(
        job=job,
        binding=system.binding,
        raw_payload={"resource_id": "private-site-k05"},
        normalized_intervals=[],
        collected_at=NOW,
        source_kind="forecast",
    )
    ForecastResult.objects.create(
        snapshot=snapshot,
        payload={
            "energy_kwh_m2": None,
            "complete": False,
            "quality_flags": ["unvalidated"],
            "reference_capacity_normalization": _stored_normalization(system.admin.pk),
        },
        published_at=NOW,
    )
    assert plant.current_configuration is not None
    CalibrationRun.objects.create(
        plant=plant,
        configuration=plant.current_configuration,
        binding=system.binding,
        requested_by=system.member,
        window_start=NOW.date(),
        window_end=NOW.date(),
        cutoff_at=NOW,
        dataset_manifest={
            "sources": {
                "2026-11-08": _stored_reference_manifest(system.binding.pk, system.admin.pk)
            }
        },
        dataset_sha256="a" * 64,
        result={"quality_flags": ["unvalidated"]},
    )
    from pyracast.incidents.candidates import sync_signals
    from pyracast.plants.outage_signals import OutageSignal

    start = NOW - timedelta(hours=3)
    end = NOW - timedelta(hours=1)
    sync_signals(
        plant.pk,
        signals=[
            OutageSignal(
                "short_stop",
                start,
                end,
                end,
                1,
                0,
                2,
                "recovered",
                {
                    "comparison_intervals": [[start.isoformat(), end.isoformat()]],
                    "reference_source": "dwd_mtg_open_meteo",
                    "provider_account_id": system.account.pk,
                    "source_site_id": "private-site-k05",
                    "authorization_reference": "private-authorization-k05",
                },
                "fixture-stop-v1",
            ),
        ],
        evaluated_at=NOW,
        evidence_start=start,
        evidence_end=end,
    )
    values = {
        "tenant_id": system.tenant.pk,
        "region_id": system.region.pk,
        "plant_id": plant.pk,
        "request_id": request.pk,
    }
    client = Client()
    client.force_login(system.member)
    routes = sorted(_get_routes(get_resolver().url_patterns))
    assert len(routes) == 19
    for route in routes:
        path = "/" + route
        for name, value in values.items():
            path = path.replace(f"<int:{name}>", str(value))
        path += QUERIES.get(route, "").format(day=job.target_date)
        response = client.get(path)
        assert response.status_code == 200, (route, response.content)
        if route.endswith("/outage-candidates/"):
            [candidate] = response.json()["results"]
            assert candidate["reference_source"] == "dwd_mtg_open_meteo"
        if route == COMPARISON_EXPORT_ROUTE:
            workbook = load_workbook(BytesIO(response.content), read_only=True)
            try:
                keys = {
                    cell
                    for sheet in workbook.worksheets
                    for row in sheet.values
                    for cell in row
                    if isinstance(cell, str)
                }
            finally:
                workbook.close()
            content = "\n".join(keys)
        else:
            content = response.content.decode()
            keys = set(_keys(response.json()))
        assert "solcast" not in content.casefold(), route
        assert not [value for value in PRIVATE_VALUES if value in content], route
        assert not PRIVATE_KEYS & keys, route


@pytest.mark.django_db(transaction=True)
def test_production_history_returns_customer_source_text_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    system, plant = case.system, case.plant
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    assert plant.current_configuration_id is not None
    change_production(
        system.member,
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=plant.current_configuration_id,
        unit="MWh",
        changes=[
            ProductionChange(
                start, start + timedelta(hours=1), None, "set", 2, source="Solcast sheet"
            )
        ],
    )
    client = Client()
    client.force_login(system.member)
    response = client.get(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/production/",
        {"start_date": DAY.isoformat(), "end_date": DAY.isoformat()},
    )
    assert response.status_code == 200
    [interval] = [row for row in response.json()["intervals"] if row["effective"]]
    assert interval["effective"]["source"] == "Solcast sheet"
    assert interval["observation"]["source"] == "Solcast sheet"


@pytest.mark.django_db(transaction=True)
def test_reminder_settings_ignore_the_request_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system(approved=True)
    client = Client()
    client.force_login(system.member)
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/"
    now = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: now)
    before = client.get(path)
    RequestAttempt.objects.create(
        provider_account=system.account,
        binding=system.binding,
        utc_day=now.astimezone(UTC).date(),
        created_at=now,
        purpose="forecast",
        outcome="succeeded",
    )
    after = client.get(path)

    assert before.status_code == after.status_code == 200
    assert before.content == after.content
