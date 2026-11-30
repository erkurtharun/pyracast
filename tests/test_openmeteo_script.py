import json

import httpx
import pytest
from django.test import override_settings
from pyracast.openmeteo.access import Mode

from scripts import openmeteo_fetch
from tests.support.openmeteo import DEMO_KEY, payload, recorded, recorder

ARGS = [
    "--model",
    "icon_global",
    "--point",
    "39.0,35.0",
    "--start",
    "2026-11-30T12:00Z",
    "--end",
    "2026-12-02T12:00Z",
]


@pytest.mark.parametrize(
    ("case", "exit_code"), [("complete", 0), ("incomplete", 1), ("refused", 2)]
)
def test_operator_command_reports_the_fetch_without_the_key(
    case: str,
    exit_code: int,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/v1/forecast" or case == "complete":
            return recorded(request)
        if case == "refused":
            return httpx.Response(403)
        answer = payload("newest-icon_global")
        answer["hourly"]["shortwave_radiation"][0] = None
        return httpx.Response(200, json=answer)

    with override_settings(DEBUG=False, PYRACAST_OPENMETEO_API_KEY=DEMO_KEY):
        assert openmeteo_fetch.main(ARGS, transport=recorder([], respond)) == exit_code

    output = capsys.readouterr()
    assert DEMO_KEY not in output.out + output.err
    assert "apikey" not in output.out + output.err
    if case == "refused":
        assert "provider_access_denied" in output.err
        return
    report = json.loads(output.out)
    assert report["mode"] == Mode.PAID
    assert report["requests"][1]["host"] == "customer-api.open-meteo.com"
    assert report["requests"][1]["params"]["start_hour"] == "2026-11-30T13:00"
    assert report["requests"][1]["call_weight"] == 1.0
    if case == "complete":
        assert report["runs"][0]["status"] == "known"
        assert report["cell"] == {"latitude": 39.0, "longitude": 35.0, "elevation_m": 1147.0}
        assert report["hours"] == 48
        assert report["missing"] == []
        values = payload("newest-icon_global")["hourly"]["shortwave_radiation"]
        assert report["ranges"]["shortwave_radiation"] == {"min": min(values), "max": max(values)}
    else:
        assert report["missing"] == [
            {"variable": "shortwave_radiation", "hour_start": "2026-11-30T12:00:00+00:00"}
        ]
        assert report["hours"] == 0
