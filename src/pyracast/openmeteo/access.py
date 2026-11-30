from dataclasses import InitVar, dataclass, field
from enum import StrEnum

from django.conf import settings
from django.views.decorators.debug import sensitive_variables as sensitive_variables


class Mode(StrEnum):
    PAID = "paid"
    FREE = "free"


@dataclass(frozen=True, kw_only=True)
class Access:
    key: str = field(repr=False)
    production: InitVar[bool]
    mode: Mode = field(init=False)

    @sensitive_variables()
    def __post_init__(self, production: bool) -> None:
        if paid_mode_problem(key=self.key, production=production):
            from .client import OpenMeteoError

            raise OpenMeteoError("paid_mode_required", retryable=False)
        key = self.key.strip()
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "mode", Mode.PAID if key else Mode.FREE)


def paid_mode_problem(*, key: str, production: bool) -> str | None:
    if production and not key.strip():
        return "PYRACAST_OPENMETEO_API_KEY is required in production."
    return None


def access_for(key: str, *, production: bool) -> Access:
    return Access(key=key, production=production)


def configured_access() -> Access:
    return access_for(settings.PYRACAST_OPENMETEO_API_KEY, production=not settings.DEBUG)
