from datetime import UTC, date, datetime, timedelta

from pyracast.forecast_method.contract import Member, PlantFacts, Site
from pyracast.method_forecasts.checking import MorningCheck, Progress
from pyracast.method_forecasts.fetching import RunCheck, RunOutcome
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.inputs import WeatherSite
from pyracast.openmeteo.access import Mode
from pyracast.plants.models import MethodIssue, PlantMethodFacts


def test_the_final_window_check_reports_late_weather_after_the_clock_steps_back() -> None:
    reference = datetime(2026, 12, 3, 5, 40, tzinfo=UTC)
    final = datetime(2026, 12, 3, 5, 55, tzinfo=UTC)
    day = date(2026, 12, 4)
    member = Member.GFS
    site = WeatherSite(
        PlantFacts(Site(40, 29, 0), "Europe/Istanbul", ()),
        PlantMethodFacts(),
        reference,
        Mode.PAID,
    )
    run = RunCheck(member, gate_run(member, reference), day, RunOutcome.REFUSED, None, True)
    check = MorningCheck(
        site, final, final - timedelta(seconds=1), Progress(()), (run,), {}, False, False
    )

    assert check.late_days([MethodIssue(target_date=day)]) == [day.isoformat()]
