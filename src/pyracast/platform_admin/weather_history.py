from datetime import UTC, datetime

from django.utils.formats import date_format, number_format
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext

from pyracast.method_forecasts.weather_history_planning import quote_weather_history
from pyracast.method_forecasts.weather_history_progress import (
    ACCESS_REFUSED,
    WeatherHistoryProgress,
    history_budget,
)
from pyracast.plants.approval import Declarations

HISTORY_ANCHOR = "weather-history"
STOP_REASONS = {
    ACCESS_REFUSED: gettext_lazy("The weather service refused access"),
    "provider_unavailable": gettext_lazy("The weather service is not responding"),
    "request_refused": gettext_lazy("The weather service refused the requests"),
    "unreadable_response": gettext_lazy("The response could not be read"),
    "provider_run_empty": gettext_lazy("The weather service returned no data"),
}
STATES = {
    "queued": gettext_lazy("Queued"),
    "loading": gettext_lazy("Loading"),
    "waiting": gettext_lazy("Waiting for production data"),
    "load_limit": gettext_lazy("Load limit reached"),
    "ready": gettext_lazy("Ready"),
    "not_needed": gettext_lazy("Not needed"),
}


def stopped_reason(reason: str) -> str:
    return _("Stopped: %(reason)s") % {"reason": STOP_REASONS[reason]}


def preparation_label(progress: WeatherHistoryProgress) -> str:
    if progress.state == "stopped":
        return stopped_reason(progress.stop_reason)
    if progress.available_at is not None:
        at = progress.available_at.astimezone(UTC)
        if progress.state == "month_limit":
            return _("Monthly limit reached · Resumes %(date)s") % {
                "date": date_format(at, "j M Y")
            }
        return _("Next attempt: %(when)s") % {"when": date_format(at, "j M Y, H:i T")}
    return str(STATES[progress.state])


def approval_estimate(shown: Declarations, now: datetime) -> tuple[str, str] | None:
    if not shown:
        return None
    plant, record = shown[0]
    if record is None:
        return None
    calls = quote_weather_history(plant, now, approval=record).planned
    if not calls:
        return None
    budget = history_budget(now)
    date = date_format(budget.resets_at, "j M Y")
    notice = _("Approving loads weather history: about %(calls)s paid calls.") % {
        "calls": number_format(calls, force_grouping=True),
    }
    if not budget.remaining:
        return notice, _(
            "This month\u2019s call limit has been reached. Loading can start from %(date)s."
        ) % {"date": date}
    if calls > budget.calls_per_load:
        return notice, _("Loading stops at %(limit)s calls.") % {
            "limit": number_format(budget.calls_per_load, force_grouping=True),
        }
    if calls > budget.remaining:
        return notice, _(
            "%(remaining)s calls are left this month; the rest loads from %(date)s."
        ) % {"remaining": number_format(budget.remaining, force_grouping=True), "date": date}
    return notice, ""


def preparation_detail(progress: WeatherHistoryProgress) -> tuple[str, str]:
    detail = ""
    if progress.total:
        detail = _("%(ready)s of %(total)s records ready · %(calls)s calls in this load") % {
            "ready": number_format(progress.ready, force_grouping=True),
            "total": number_format(progress.total, force_grouping=True),
            "calls": number_format(progress.calls, force_grouping=True),
        }
    unavailable = ""
    if progress.unavailable:
        unavailable = ngettext(
            "%(count)s record unavailable",
            "%(count)s records unavailable",
            progress.unavailable,
        ) % {"count": number_format(progress.unavailable, force_grouping=True)}
    return detail, unavailable
