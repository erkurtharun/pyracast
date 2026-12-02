from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime

from django.utils import timezone

from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.store import store_series
from pyracast.openmeteo.access import Access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.fetch import fetch_run
from pyracast.openmeteo.series import HourWindow, Model

from .assemble import WeatherIndex, daylight_starts, horizons, hours_on
from .gate import DAY, history_candidates, target_candidates
from .inputs import WeatherSite, held_weather, read_weather

LAST_REQUEST_START = 100.0


class FetchBudgetError(Exception):
    pass


@dataclass
class Fetches:
    access: Access
    site: WeatherSite
    elapsed: Callable[[], float]
    final_attempt: bool
    outcomes: dict[str, str] = field(default_factory=dict)
    index: WeatherIndex = field(default_factory=lambda: WeatherIndex(()))

    def _fetch(self, member: Member, run: datetime) -> None:
        key = f"{member.value}/{run.isoformat()}"
        if key in self.outcomes:
            return
        held = held_weather(self.site.point, self.access.mode).filter(
            model=member.value, kind="single_run", first_hour=run
        )
        row = held.first()
        if row is None:
            if self.elapsed() >= LAST_REQUEST_START:
                raise FetchBudgetError
            window = HourWindow(run, run + 3 * DAY)
            model = Model(member.value)
            try:
                series = fetch_run(
                    self.access, model, self.site.point, run, window, now=timezone.now
                )
            except OpenMeteoError as error:
                self.outcomes[key] = error.code
                if error.status_code != 400 and not self.final_attempt:
                    raise
                return
            store_series(HistoryItem(model, "single_run", run, window), series, self.site.point)
            row = held.get()
        self.index.add(read_weather(row))

    def run(self) -> None:
        plant, slot = self.site.plant, self.site.slot
        tomorrow, after = horizons(slot, plant.timezone)
        recent = tuple(
            day
            for offset in (1, 2, 3)
            if (day := tomorrow - offset * DAY) >= self.site.facts.history_from
        )
        for day in (tomorrow, after):
            self.run_target(day)
        for day in recent:
            self._walk_day(day, history_lead=tomorrow)

    def run_target(self, day: date) -> None:
        self._walk_day(day)

    def _walk_day(self, day: date, *, history_lead: date | None = None) -> None:
        plant, slot = self.site.plant, self.site.slot
        starts = hours_on(day, plant.timezone)
        sun_up = daylight_starts(plant.site, starts)
        for member in Member:
            candidates = (
                target_candidates(member, slot, day)
                if history_lead is None
                else history_candidates(member, slot, day, history_lead)
            )
            for run in candidates:
                if (member, run) not in self.index.named:
                    self._fetch(member, run)
                if (
                    self.index.named_run(member, day, (run,), starts, sun_up.__contains__)
                    is not None
                ):
                    break
                if (member, run) in self.index.named:
                    key = f"{member.value}/{run.isoformat()}"
                    self.outcomes[f"{key}/{day.isoformat()}"] = "incomplete_daylight"
