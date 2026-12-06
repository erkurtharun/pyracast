import secrets
from datetime import UTC, datetime, timedelta
from enum import Enum, auto

from pyracast.provider_retry import MAX_RETRY_AT

MAX_FAILURES = 6
RETRY_MINUTES = (1, 5, 15, 60)


class DeliveryOutcome(Enum):
    NEUTRAL = auto()
    SUCCESSFUL = auto()
    UNCONFIRMED_REFUSALS = auto()


def delivery_retry_at(now: datetime, failures: int, retry_after: int | None) -> datetime:
    start = min(now.astimezone(UTC), MAX_RETRY_AT)
    if retry_after is None:
        delay = timedelta(minutes=RETRY_MINUTES[min(failures - 1, len(RETRY_MINUTES) - 1)])
        delay += timedelta(seconds=secrets.randbelow(31))
    else:
        delay = timedelta(seconds=retry_after)
    return start + min(delay, MAX_RETRY_AT - start)
