import json
import logging
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from time import monotonic
from urllib.parse import quote, quote_plus

import httpx

from pyracast.outbound import TIMEOUT, UnboundedResponseError, read_bounded
from pyracast.provider_retry import retry_after_seconds, retryable_status

from .access import Access, Mode, sensitive_variables

MAX_QUERY_HOURS = 336
FORECAST_PATH = "/v1/forecast"
FIXED_PARAMS = (
    ("timezone", "GMT"),
    ("wind_speed_unit", "ms"),
    ("timeformat", "iso8601"),
    ("cell_selection", "land"),
)
_REDIRECT_TARGET = "pyracast_openmeteo_redirect_target"


class Endpoint(StrEnum):
    FORECAST = "forecast"
    PREVIOUS_RUNS = "previous_runs"
    SINGLE_RUNS = "single_runs"


HOSTS: Mapping[tuple[Mode, Endpoint], str] = {
    (Mode.FREE, Endpoint.FORECAST): "api.open-meteo.com",
    (Mode.FREE, Endpoint.PREVIOUS_RUNS): "previous-runs-api.open-meteo.com",
    (Mode.FREE, Endpoint.SINGLE_RUNS): "single-runs-api.open-meteo.com",
    (Mode.PAID, Endpoint.FORECAST): "customer-api.open-meteo.com",
    (Mode.PAID, Endpoint.PREVIOUS_RUNS): "customer-previous-runs-api.open-meteo.com",
    (Mode.PAID, Endpoint.SINGLE_RUNS): "customer-single-runs-api.open-meteo.com",
}


class OpenMeteoError(Exception):
    def __init__(
        self,
        code: str,
        *,
        retryable: bool,
        retry_after_seconds: int | None = None,
        status_code: int | None = None,
        reason: str | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds
        self.status_code = status_code
        self.reason = reason


@dataclass(frozen=True)
class RequestRecord:
    mode: Mode
    endpoint: Endpoint
    host: str
    path: str
    params: tuple[tuple[str, str], ...]
    fetched_at: datetime
    call_weight: float


def call_weight(variables: int, hours: int) -> float:
    return max(variables / 10, 1.0) * max(hours / MAX_QUERY_HOURS, 1.0)


_wire_keys: ContextVar[tuple[str, ...]] = ContextVar("openmeteo_wire_keys", default=())


def _redact(message: str, spellings: tuple[str, ...]) -> str:
    for spelling in spellings:
        message = message.replace(spelling, "***")
    return message


class _WireKeyFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if spellings := _wire_keys.get():
            record.msg = _redact(record.getMessage(), spellings)
            record.args = ()
        return True


_wire_filter = _WireKeyFilter()
# Logger filters run at the source, where HTTPX emits URLs and HTTPCore traces response headers.
for _logger in (
    "httpx",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.proxy",
    "httpcore.socks",
):
    logging.getLogger(_logger).addFilter(_wire_filter)


def _detach_redirect_target(response: httpx.Response) -> None:
    # HTTPX constructs a redirect request even with follow_redirects disabled.
    if response.has_redirect_location:
        response.extensions[_REDIRECT_TARGET] = response.headers.pop("Location")


def open_client(transport: httpx.BaseTransport | None) -> httpx.Client:
    return httpx.Client(
        timeout=TIMEOUT,
        follow_redirects=False,
        transport=transport,
        headers={"User-Agent": "pyracast/1", "Accept-Encoding": "identity"},
        event_hooks={"response": [_detach_redirect_target]},
    )


def get_json(
    client: httpx.Client,
    access: Access,
    endpoint: Endpoint,
    path: str,
    params: tuple[tuple[str, str], ...],
    now: Callable[[], datetime],
) -> tuple[object, RequestRecord]:
    fetched_at = now()
    if fetched_at.tzinfo != UTC:
        raise ValueError("The fetch clock must return UTC.")
    record = RequestRecord(
        access.mode, endpoint, HOSTS[access.mode, endpoint], path, params, fetched_at, 1.0
    )
    result = _exchange(client, access, record)
    if isinstance(result, OpenMeteoError):
        raise result
    return result, record


@sensitive_variables()
def _exchange(client: httpx.Client, access: Access, record: RequestRecord) -> object:
    key = access.key
    params = dict(record.params)
    spellings: tuple[str, ...] = ()
    if key:
        try:
            encoded = key.encode()
        except UnicodeEncodeError:
            return OpenMeteoError("provider_access_denied", retryable=False)
        params["apikey"] = key
        spellings = tuple(
            sorted(
                {key, quote(key, safe=""), quote_plus(key), repr(encoded)[2:-1]},
                key=len,
                reverse=True,
            )
        )

    with _wire_keys.set(spellings):
        started = monotonic()
        try:
            with client.stream(
                "GET", f"https://{record.host}{record.path}", params=params
            ) as response:
                redirect_target = response.extensions.get(_REDIRECT_TARGET, "")
                if _echoes_key(redirect_target, spellings) or any(
                    _echoes_key(part, spellings)
                    for header in response.headers.multi_items()
                    for part in header
                ):
                    return OpenMeteoError("unsafe_provider_response", retryable=False)
                body = read_bounded(response, started)
                status = response.status_code
                retry_after = response.headers.get("Retry-After")
        except UnboundedResponseError as error:
            if error.too_large:
                return OpenMeteoError("provider_response_too_large", retryable=False)
            return OpenMeteoError("provider_request_failed", retryable=True)
        except httpx.DecodingError:
            return OpenMeteoError("invalid_provider_schema", retryable=False)
        except httpx.HTTPError, httpx.InvalidURL:
            return OpenMeteoError("provider_request_failed", retryable=True)

    if any(spelling.encode() in body for spelling in spellings):
        return OpenMeteoError("unsafe_provider_response", retryable=False)
    payload = _decode_json(body)
    if spellings and _contains_key(payload, spellings):
        return OpenMeteoError("unsafe_provider_response", retryable=False)
    if not 200 <= status < 300:
        return _status_error(status, retry_after, payload, spellings)
    return payload


def _decode_json(body: bytes) -> object:
    try:
        return json.loads(body.decode("utf-8"))
    except ValueError, RecursionError:
        return None


def _echoes_key(value: str, spellings: tuple[str, ...]) -> bool:
    return any(spelling in value for spelling in spellings)


def _contains_key(payload: object, spellings: tuple[str, ...]) -> bool:
    pending = [payload]
    while pending:
        value = pending.pop()
        if isinstance(value, str) and _echoes_key(value, spellings):
            return True
        if isinstance(value, dict):
            pending.extend(value)
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return False


def _status_error(
    status: int, retry_after: str | None, payload: object, spellings: tuple[str, ...]
) -> OpenMeteoError:
    if retryable_status(status):
        seconds = retry_after_seconds(retry_after) if status in {429, 503} else None
        return OpenMeteoError(
            "provider_request_failed",
            retryable=True,
            status_code=status,
            retry_after_seconds=seconds,
        )
    if status in {401, 403}:
        return OpenMeteoError("provider_access_denied", retryable=False, status_code=status)
    reason = None
    if status == 400 and isinstance(payload, dict) and payload.get("error") is True:
        text = payload.get("reason")
        if isinstance(text, str):
            printable = "".join(character for character in text if character.isprintable())
            reason = _redact(printable, spellings)[:300]
    return OpenMeteoError("provider_refused", retryable=False, status_code=status, reason=reason)
