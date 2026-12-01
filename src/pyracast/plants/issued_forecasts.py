from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from django.db.models import F, Q, QuerySet

from .models import ForecastSeries, MethodIssue, MethodIssueOrigin, MethodIssueStatus
from .published_series import published_series_by_day as published_series_by_day


@dataclass(frozen=True, slots=True)
class Issued:
    issue: MethodIssue


@dataclass(frozen=True, slots=True)
class MethodDay:
    series: ForecastSeries
    issue: MethodIssue | None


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


def method_days(plant_id: int, first: date, last: date, now: datetime) -> dict[date, MethodDay]:
    days = {
        day: MethodDay(series, None)
        for day, series in published_series_by_day(plant_id, first, last).items()
        if series is not ForecastSeries.SOLCAST
    }
    if not days:
        return days
    days_by_series: defaultdict[ForecastSeries, list[date]] = defaultdict(list)
    for day, selection in days.items():
        days_by_series[selection.series].append(day)
    applicable = Q()
    for series, target_dates in days_by_series.items():
        applicable |= Q(version=series, target_date__in=target_dates)
    issues = (
        _eligible_issues(plant_id, now)
        .filter(applicable, issued_at__lt=F("cutoff_at"))
        .order_by("target_date", "-slot_at", "-issued_at", "-pk")
        .distinct("target_date")
    )
    for issue in issues:
        days[issue.target_date] = MethodDay(days[issue.target_date].series, issue)
    return days


def method_day(plant_id: int, day: date, now: datetime) -> MethodDay | None:
    return method_days(plant_id, day, day, now).get(day)


def retrospective_days(
    plant_id: int, first: date, last: date, today: date
) -> dict[date, MethodIssue]:
    issues = (
        MethodIssue.objects.filter(
            plant_id=plant_id,
            origin=MethodIssueOrigin.RETROSPECTIVE,
            status=MethodIssueStatus.ISSUED,
            mode="paid",
            version=ForecastSeries.OPEN_BLEND_V2,
            target_date__range=(first, min(last, today - timedelta(days=1))),
        )
        .order_by("target_date", "-slot_at", "-issued_at", "-pk")
        .distinct("target_date")
    )
    return {issue.target_date: issue for issue in issues}


def issue_is_stale(issue: MethodIssue, now: datetime) -> bool:
    return min(now, issue.cutoff_at) - issue.issued_at > timedelta(days=1)
