from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, TypedDict, cast

from django.db.models import F, Q, QuerySet, Subquery, Value
from django.db.models.fields.json import KeyTransform
from django.db.models.functions import Coalesce

from pyracast.forecasts.faults import DamagedStoredDataError, decoding, log_fault
from pyracast.forecasts.selection import ForecastOption, day_total, is_day_ahead
from pyracast.plants.forecast_archive import forecast_cutoff
from pyracast.plants.forecasting import stored_figure

from .models import (
    ForecastSeries,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    PlantConfiguration,
)

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations


ISSUE_STALE_AFTER = timedelta(days=1, minutes=15)


@dataclass(frozen=True, slots=True)
class Issued:
    issue: MethodIssue


class _IssueSummary(TypedDict):
    daylight: object
    complete: object
    energy_mwh: object


def _eligible_issues(plant_id: int, known_by: datetime) -> QuerySet[MethodIssue]:
    return MethodIssue.objects.filter(
        plant_id=plant_id,
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
        issued_at__lte=known_by,
    ).select_related("configuration__binding")


def issued_days(
    plant_id: int,
    first: date,
    last: date,
    *,
    known_by: datetime,
    slot_until: datetime | None = None,
) -> dict[date, Issued]:
    issues = _eligible_issues(plant_id, known_by).filter(
        version=ForecastSeries.OPEN_BLEND_V2, target_date__range=(first, last)
    )
    if slot_until is not None:
        issues = issues.filter(slot_at__lte=slot_until)
    issues = issues.order_by("target_date", "-slot_at", "-issued_at", "-pk").distinct("target_date")
    return {issue.target_date: Issued(issue) for issue in issues}


def last_issued_at(plant_id: int, now: datetime) -> datetime | None:
    return (
        _eligible_issues(plant_id, now)
        .filter(version=ForecastSeries.OPEN_BLEND_V2)
        .order_by("-issued_at")
        .values_list("issued_at", flat=True)
        .first()
    )


def issue_options(
    plant_id: int, target_dates: Collection[date], *, known_by: datetime, today: date
) -> dict[date, tuple[ForecastOption, ...]]:
    hourly = KeyTransform("60", "payloads")
    issues = (
        _eligible_issues(plant_id, known_by)
        .filter(
            Q(target_date__gte=today) | Q(issued_at__lt=F("cutoff_at")),
            version=ForecastSeries.OPEN_BLEND_V2,
            target_date__in=target_dates,
        )
        .only(
            "target_date",
            "slot_at",
            "issued_at",
            "configuration__binding__timezone",
            "configuration__binding__latitude",
            "configuration__binding__longitude",
        )
        .annotate(
            daylight=KeyTransform("daylight", hourly),
            complete=KeyTransform("complete", hourly),
            energy_mwh=KeyTransform("energy_mwh", hourly),
        )
        .order_by("target_date", "-slot_at", "-issued_at", "-pk")
    )
    cutoffs: dict[tuple[int, date], datetime] = {}
    by_day: defaultdict[date, list[ForecastOption]] = defaultdict(list)
    for issue in issues:
        day = issue.target_date
        try:
            total = _option_total(issue)
        except DamagedStoredDataError as damage:
            log_fault("plant", plant_id, day, "options", damage)
            continue
        binding = cast(PlantConfiguration, issue.configuration).binding
        key = (binding.pk, day)
        if key not in cutoffs:
            cutoffs[key] = forecast_cutoff(day - timedelta(days=1), binding)
        by_day[day].append(
            ForecastOption(
                issue.pk,
                issue.issued_at,
                is_day_ahead(issue.issued_at, cutoffs[key], by_approval=False),
                total,
                slot_at=issue.slot_at,
            )
        )
    return {day: tuple(options) for day, options in by_day.items()}


def _option_total(row: WithAnnotations[MethodIssue, _IssueSummary]) -> float | None:
    with decoding("method_issue", row.pk):
        summary = {"complete": row.complete, "energy_mwh": row.energy_mwh}
        _check_summary(summary)
        daylight = row.daylight
        if daylight is not None:
            if not isinstance(daylight, dict) or not isinstance(daylight["status"], str):
                raise TypeError("A stored daylight summary has an invalid shape.")
            _check_summary(daylight)
        return day_total(summary | {"daylight": daylight})


def _check_summary(summary: Mapping[str, object]) -> None:
    if not isinstance(summary["complete"], bool):
        raise TypeError("A stored summary needs a completeness flag.")
    stored_figure(summary.get("energy_mwh"))


def issues_by_id(plant_id: int, ids: Collection[int]) -> dict[int, MethodIssue]:
    return (
        MethodIssue.objects.filter(plant_id=plant_id)
        .select_related("configuration__binding")
        .in_bulk(ids)
    )


def retrospective_days(
    plant_id: int, first: date, last: date, today: date
) -> dict[date, MethodIssue]:
    paid_issues = MethodIssue.objects.filter(
        plant_id=plant_id,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
        version=ForecastSeries.OPEN_BLEND_V2,
    )
    first_live_day = (
        paid_issues.filter(origin=MethodIssueOrigin.LIVE, issued_at__lt=F("cutoff_at"))
        .order_by("target_date")
        .values("target_date")[:1]
    )
    issues = (
        paid_issues.filter(
            origin=MethodIssueOrigin.RETROSPECTIVE,
            target_date__range=(first, min(last, today - timedelta(days=1))),
            target_date__lt=Coalesce(Subquery(first_live_day), Value(today)),
        )
        .only("target_date", "slot_at", "issued_at", "payloads")
        .order_by("target_date", "-slot_at", "-issued_at", "-pk")
        .distinct("target_date")
    )
    return {issue.target_date: issue for issue in issues}


def issue_is_stale(issue: MethodIssue, now: datetime) -> bool:
    return now - issue.issued_at > ISSUE_STALE_AFTER
