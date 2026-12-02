from collections.abc import Mapping
from datetime import date
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.contrib.auth.models import User
from django.http import Http404, HttpRequest, HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext
from django.views.decorators.http import require_http_methods, require_safe

from pyracast.db import read_snapshot
from pyracast.errors import DomainError, ErrorCode
from pyracast.method_forecasts.retrospective import (
    MAX_UNITS,
    Period,
    RequestPage,
    RetrospectivePage,
    request_progress,
    retrospective_page,
    start_retrospective,
)
from pyracast.platform_admin.forms import add_refusal, form_data
from pyracast.platform_admin.plant_names import first_plant_name
from pyracast.regions.models import Region

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite

REASONS = {
    "too_few_members": gettext_lazy("Weather data missing"),
    "missing_hours": gettext_lazy("Weather data missing"),
    "short_meter_history": gettext_lazy("Production history too short"),
    "short_analog_history": gettext_lazy("Production history too short"),
    "facts_incomplete": gettext_lazy("Plant details missing"),
    "no_configuration": gettext_lazy("No technical details"),
    "unsupported_mounting": gettext_lazy("Mounting type not supported"),
    "method_error": gettext_lazy("Calculation error"),
    "attempts_exhausted": gettext_lazy("Attempts failed"),
}
STATES = {
    "computed": gettext_lazy("Calculated"),
    "already_there": gettext_lazy("Already saved"),
    "not_computed": gettext_lazy("Not calculated"),
    "pending": gettext_lazy("Waiting"),
    "retry": gettext_lazy("Waiting"),
    "running": gettext_lazy("Calculating"),
}


class RetrospectiveForm(forms.Form):
    first_day = forms.DateField(
        label=gettext_lazy("First forecast day"),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        input_formats=["%Y-%m-%d"],
    )
    last_day = forms.DateField(
        label=gettext_lazy("Last forecast day"),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        input_formats=["%Y-%m-%d"],
    )
    times = forms.MultipleChoiceField(
        label=gettext_lazy("Update times (plant time, day before)"),
        widget=forms.CheckboxSelectMultiple,
        error_messages={
            "required": gettext_lazy("Choose at least one update time."),
            "invalid_choice": gettext_lazy("Choose a valid update time."),
        },
    )
    expected_facts = forms.IntegerField(min_value=1, widget=forms.HiddenInput)

    def __init__(
        self, data: QueryDict | None, *, period: Period, initial: Mapping[str, object]
    ) -> None:
        super().__init__(data, initial=dict(initial))
        self.period = period
        attrs = {"min": period.first.isoformat(), "max": period.last.isoformat()}
        for name in ("first_day", "last_day"):
            self.fields[name].widget.attrs.update(attrs)
        times = cast(forms.MultipleChoiceField, self.fields["times"])
        times.choices = [(clock, clock) for clock in period.times]
        if len(period.times) == 1:
            times.widget = forms.MultipleHiddenInput()

    def clean(self) -> dict[str, Any]:
        values = self.cleaned_data
        for name in ("first_day", "last_day"):
            day = values.get(name)
            if day is not None and not self.period.first <= day <= self.period.last:
                self.add_error(
                    name,
                    _("Choose days between %(first)s and %(last)s.")
                    % {"first": self.period.first, "last": self.period.last},
                )
        times = self.chosen_times()
        if len(times) != len(set(times)):
            self.add_error("times", _("Choose a valid update time."))
        first, last = values.get("first_day"), values.get("last_day")
        if first is not None and last is not None:
            if first > last:
                self.add_error("last_day", _("The last forecast day must not be before the first."))
            elif "times" in values and (last - first).days + 1 > (days := MAX_UNITS // len(times)):
                self.add_error(
                    "last_day",
                    ngettext(
                        "With these times, choose up to %(days)s day.",
                        "With these times, choose up to %(days)s days.",
                        days,
                    )
                    % {"days": days},
                )
        return values

    def chosen_times(self) -> tuple[str, ...]:
        return tuple(self.cleaned_data.get("times", ()))


def ticked_time(default_times: tuple[str, ...], not_held: Mapping[str, int]) -> str | None:
    if default_times:
        return default_times[0]
    return max((clock for clock, count in not_held.items() if count), default=None)


def _initial_day(query: QueryDict, name: str, period: Period) -> date:
    try:
        day = date.fromisoformat(query.get(name, ""))
    except ValueError:
        return period.last
    return day if period.first <= day <= period.last else period.last


def initial_choices(query: QueryDict, period: Period, default_time: str) -> dict[str, object]:
    first = _initial_day(query, "first_day", period)
    last = _initial_day(query, "last_day", period)
    if first > last:
        first = last = period.last
    times = query.getlist("times")
    if not (times and len(times) == len(set(times)) and set(times) <= set(period.times)):
        times = [default_time]
    return {"first_day": first, "last_day": last, "times": times}


def _number(query: QueryDict, name: str, default: int) -> int:
    try:
        return int(query.get(name, str(default)))
    except ValueError:
        return default


def _result(region_id: int, query: QueryDict) -> RequestPage | None:
    request_id = _number(query, "request", 0) if "request" in query else None
    result = request_progress(
        region_id,
        request_id,
        page=max(1, _number(query, "page", 1)),
        failed_only=query.get("failed") == "1",
    )
    if request_id is not None and result is None:
        raise Http404
    return result


def _page_url(region_id: int) -> str:
    return reverse("admin:workspace_retrospective", args=(region_id,))


def _result_url(path: str, request_id: int, *, page: int, failed: bool) -> str:
    query = {"request": request_id, "page": page}
    if failed:
        query["failed"] = 1
    return f"{path}?{urlencode(query)}"


def _progress_context(result: RequestPage | None, region_id: int, failed: bool) -> dict[str, Any]:
    fragment_url = reverse("admin:workspace_retrospective_progress", args=(region_id,))
    if result is None:
        return {"progress_url": fragment_url, "progress_state": "idle"}
    progress = result.progress
    page = result.pagination
    url = _page_url(region_id)
    return {
        "progress": progress,
        "progress_state": progress.status,
        "progress_url": _result_url(fragment_url, progress.id, page=page.number, failed=failed),
        "results": [
            {
                "day": row.target_date,
                "time": row.time,
                "status": STATES[row.state],
                "reason": REASONS[row.reason] if row.reason else "",
            }
            for row in result.results
        ],
        "result_page": page,
        "result_links": {
            "previous": _result_url(url, progress.id, page=page.number - 1, failed=failed)
            if page.has_previous()
            else "",
            "next": _result_url(url, progress.id, page=page.number + 1, failed=failed)
            if page.has_next()
            else "",
        },
        "filter_url": _result_url(url, progress.id, page=1, failed=not failed),
        "failed_only": failed,
    }


def _form(request: HttpRequest, overview: RetrospectivePage | None) -> RetrospectiveForm | None:
    if overview is None or overview.period is None:
        return None
    period = overview.period
    default_time = ticked_time(overview.default_times, overview.not_held)
    if default_time is None:
        return None
    initial = initial_choices(request.GET, period, default_time)
    initial["expected_facts"] = overview.expected_facts
    return RetrospectiveForm(form_data(request), period=period, initial=initial)


def _start(request: HttpRequest, region_id: int, form: RetrospectiveForm) -> HttpResponse:
    values = form.cleaned_data
    saved = start_retrospective(
        cast(User, request.user),
        region_id,
        values["first_day"],
        values["last_day"],
        form.chosen_times(),
        expected_facts=values["expected_facts"],
        now=timezone.now(),
    )
    if saved.status == "finished":
        messages.info(request, _("The selected results are already saved."))
    else:
        messages.success(request, _("Calculation queued."))
    return redirect(f"{_page_url(region_id)}?request={saved.pk}")


def _redirect_to_running_calculation(request: HttpRequest, region_id: int) -> HttpResponse:
    messages.info(request, _("A calculation is in progress for this plant."))
    return redirect(_page_url(region_id))


@require_http_methods(["GET", "POST"])
def retrospective(request: HttpRequest, region_id: int, *, site: PlatformAdminSite) -> HttpResponse:
    with read_snapshot():
        regions = Region.objects.active().select_related("tenant")
        region = get_object_or_404(
            regions.annotate(plant_name=first_plant_name("pk", "name")), pk=region_id
        )
        overview = retrospective_page(region_id, timezone.now())
        current = overview.current if overview is not None else None
        open_request = current is not None and current.status == "open"
        form = None if open_request else _form(request, overview)
        if request.method == "POST" and form is None:
            if open_request:
                return _redirect_to_running_calculation(request, region_id)
            return redirect(_page_url(region_id))
        result = _result(region_id, request.GET)
    if request.method == "POST" and form is not None and form.is_valid():
        try:
            return _start(request, region_id, form)
        except DomainError as refusal:
            if refusal.code == ErrorCode.PENDING_REQUEST_LIMIT:
                return _redirect_to_running_calculation(request, region_id)
            if refusal.code == ErrorCode.NOT_FOUND:
                raise Http404 from refusal
            if refusal.code == ErrorCode.CONFLICT:
                details = cast(Mapping[str, int], refusal.details)
                data = request.POST.copy()
                data["expected_facts"] = str(details["expected_facts"])
                form = RetrospectiveForm(data, period=form.period, initial=form.initial)
                form.add_error(None, _("Plant details changed. Check your selection."))
            elif refusal.code == ErrorCode.INVALID_REQUEST and refusal.field == "times":
                form.add_error(
                    "times",
                    _("This time does not occur on the chosen day. Choose another day or time."),
                )
            else:
                add_refusal(form, refusal)
    context = _progress_context(result, region_id, request.GET.get("failed") == "1")
    return site.workspace_response(
        request,
        "plants",
        _("Past-day calculation"),
        {
            **context,
            "region": region,
            "period": overview.period if overview is not None else None,
            "no_days_left": overview is not None
            and overview.settled
            and not any(overview.not_held.values()),
            "form": form,
            "whole_period_url": (_whole_period_url(request.GET, form) if form is not None else ""),
            "recent": overview.recent if overview is not None else (),
        },
        status=400 if request.method == "POST" else 200,
        template="retrospective",
    )


def _whole_period_url(query: QueryDict, form: RetrospectiveForm) -> str:
    linked = query.copy()
    linked["first_day"] = str(form.period.first)
    linked["last_day"] = str(form.period.last)
    times = form["times"]
    linked.setlist("times", form.period.times if times.is_hidden else times.value())
    return f"?{linked.urlencode()}"


@require_safe
def retrospective_progress(
    request: HttpRequest, region_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    with read_snapshot():
        get_object_or_404(Region.objects.active(), pk=region_id)
        result = _result(region_id, request.GET)
    return render(
        request,
        "admin/workspace/retrospective_progress.html",
        _progress_context(result, region_id, request.GET.get("failed") == "1"),
    )
