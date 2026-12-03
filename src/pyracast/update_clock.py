from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

MORNING_UTC = time(5, 40, tzinfo=UTC)
# The morning keeps the 05:50 run set while giving late runs until 05:55.
WINDOW_CHECKS_UTC = tuple(time(5, minute, tzinfo=UTC) for minute in (40, 45, 50, 55))
CATCH_UP_CHECKS_UTC = tuple(
    time(hour, minute, tzinfo=UTC) for hour in (6, 7, 8) for minute in (25, 55)
)
QUALIFIED_ZONES = frozenset({"Europe/Istanbul"})


def morning_of(moment: datetime) -> datetime:
    utc = moment.astimezone(UTC)
    reference = datetime.combine(utc.date(), MORNING_UTC)
    return reference if reference <= utc else reference - timedelta(days=1)


def is_morning(moment: datetime) -> bool:
    return moment == morning_of(moment)


def window_checks(reference: datetime) -> tuple[datetime, ...]:
    day = reference.astimezone(UTC).date()
    return tuple(datetime.combine(day, clock) for clock in WINDOW_CHECKS_UTC)


def catch_up_checks(reference: datetime) -> tuple[datetime, ...]:
    day = reference.astimezone(UTC).date()
    return tuple(datetime.combine(day, clock) for clock in CATCH_UP_CHECKS_UTC)


def check_deadline(reference: datetime, check: datetime) -> datetime:
    catch_up = catch_up_checks(reference)
    end = catch_up[-1] + (catch_up[-1] - catch_up[-2])
    return next(at for at in (*window_checks(reference), *catch_up, end) if at > check)


def morning_clock(day: date, zone: str) -> str:
    return datetime.combine(day, MORNING_UTC).astimezone(ZoneInfo(zone)).strftime("%H:%M")


def qualified_zone(name: str) -> bool:
    return name in QUALIFIED_ZONES
