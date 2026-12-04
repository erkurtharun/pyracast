import json
import time
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from pyracast.epias import AUTH_URL, BASE_URL, EpiasClient, EpiasError, EpiasScheduleUnit
from tests.support.epias import PASSWORD, TICKET, USERNAME

DAY = date(2025, 12, 2)
UNIT = 841
ORG = 37
EIC = "40W000000000841Z"


def kgup_row(hour: int = 0, **changes: object) -> dict[str, object]:
    return {
        "date": f"2025-12-02T{hour:02d}:00:00+03:00",
        "time": f"{hour:02d}:00",
        "gunes": 0 if hour < 8 else 12.125,
        "toplam": 0 if hour < 8 else 12.125,
    } | changes


def test_first_kgup_catalog_and_first_version_keep_explicit_identifier_and_interval() -> None:
    pages: list[int] = []
    new_y = "40W000000000842Z"

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        assert request.headers["TGT"] == TICKET
        assert request.method == "POST"
        body = json.loads(request.content)
        if url == f"{BASE_URL}/uevcb-list":
            assert body == {"organizationId": ORG, "startDate": "2025-12-02T00:00:00+03:00"}
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": UNIT, "eic": EIC, "name": "Unit 1"},
                        {"id": 842, "eic": new_y, "name": "Unit 2"},
                        {"id": 843},
                    ]
                },
            )
        assert url == f"{BASE_URL}/dpp-first-version"
        assert body == {
            "startDate": "2025-12-02T00:00:00+03:00",
            "endDate": "2025-12-02T23:00:00+03:00",
            "region": "TR1",
            "organizationId": ORG,
            "uevcbId": UNIT,
            "page": {"number": len(pages) + 1, "size": 10},
        }
        page = body["page"]["number"]
        pages.append(page)
        items = [
            kgup_row(
                hour,
                date=f"2025-12-02T{0 if page == 1 else hour:02d}:00:00+03:00",
                organizationId=ORG,
                uevcbId=UNIT,
            )
            for hour in reversed(range((page - 1) * 10, min(page * 10, 24)))
        ]
        return httpx.Response(
            200,
            json={
                "items": items,
                "page": {"number": page, "size": 10, "total": 24},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD, page_size=10)
        assert client.schedule_units(ORG, DAY) == (
            EpiasScheduleUnit(UNIT, EIC, "Unit 1"),
            EpiasScheduleUnit(842, new_y, "Unit 2"),
            EpiasScheduleUnit(843, None, None),
        )
        result = client.first_kgup(ORG, UNIT, DAY)
    assert (result.organization_id, result.uevcb_id, result.target_date) == (ORG, UNIT, DAY)
    assert result.retrieved_at.tzinfo is UTC
    assert pages == [1, 2, 3]
    start = datetime(2025, 12, 1, 21, tzinfo=UTC)
    assert [hour.interval_start for hour in result.hours] == [
        start + timedelta(hours=i) for i in range(24)
    ]
    assert [hour.planned_mwh for hour in result.hours] == [Decimal(0)] * 8 + [
        Decimal("12.125")
    ] * 16


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ({"items": []}, None),
        ({"items": [], "page": {"number": 1, "size": 100, "total": None}}, None),
        ([kgup_row()], "epias_official_schedule_partial"),
        ([kgup_row(gunes=None)], "epias_official_schedule_partial"),
        ([kgup_row(toplam=None)], "epias_official_schedule_partial"),
        ([kgup_row(time=None)], "invalid_epias_interval"),
        ([kgup_row(date="2025-12-02T00:00:00")], "invalid_epias_interval"),
        ([kgup_row(date="2025-12-02T08:00:00+03:00")], "invalid_epias_interval"),
        ([kgup_row(date="bad")], "invalid_epias_interval"),
        ([kgup_row(date="2025-12-01T00:00:00+03:00")], "invalid_epias_interval"),
        ([kgup_row(uevcbId=UNIT + 1)], "epias_schedule_identity_mismatch"),
        ([kgup_row(toplam=2)], "epias_schedule_not_solar_only"),
        ([kgup_row(ruzgar=2)], "epias_schedule_not_solar_only"),
        ([kgup_row(gunes=0.0000001, toplam=0.0000001)], "invalid_epias_energy"),
        ([kgup_row(gunes=True)], "invalid_epias_energy"),
        ([kgup_row(), kgup_row()], "duplicate_epias_timestamps"),
        (
            {"items": [], "page": {"number": 1, "size": 100, "total": 25}},
            "invalid_epias_pagination",
        ),
        ({"items": [], "page": {"number": 2, "size": 100, "total": 0}}, "invalid_epias_pagination"),
        ({"items": [], "page": {"number": 1, "size": 99, "total": 0}}, "invalid_epias_pagination"),
        ({"items": [], "page": {"number": 1, "size": 100, "total": 1}}, "invalid_epias_pagination"),
    ],
)
def test_empty_availability_and_unusable_results_remain_distinct(
    payload: dict[str, object] | list[dict[str, object]],
    code: str | None,
) -> None:
    answer = (
        {
            "items": payload,
            "page": {"number": 1, "size": 100, "total": len(payload)},
        }
        if isinstance(payload, list)
        else payload
    )

    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        assert str(request.url) == f"{BASE_URL}/dpp-first-version"
        return httpx.Response(200, json=answer)

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD)
        if code is None:
            assert client.first_kgup(ORG, UNIT, DAY).hours == ()
        else:
            with pytest.raises(EpiasError, match=code):
                client.first_kgup(ORG, UNIT, DAY)


@pytest.mark.parametrize(
    ("items", "code"),
    [
        (None, "invalid_epias_schema"),
        ([{"id": UNIT}, {"id": UNIT}], "ambiguous_epias_schedule_identity"),
        ([{"id": 0}], "invalid_epias_schedule_identity"),
    ],
)
def test_catalog_rejects_invalid_or_ambiguous_identifiers(items: object, code: str) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        return httpx.Response(200, json={"items": items})

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD)
        with pytest.raises(EpiasError, match=code):
            client.schedule_units(ORG, DAY)
        for org, unit in ((ORG, 0), (0, UNIT)):
            with pytest.raises(EpiasError, match="invalid_epias_schedule_identity"):
                client.first_kgup(org, unit, DAY)
        with pytest.raises(EpiasError, match="epias_deadline_exceeded"):
            client.first_kgup(ORG, UNIT, DAY, deadline=time.monotonic() - 1)


def test_first_version_checks_pagination_totals_stay_stable() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        number = json.loads(request.content)["page"]["number"]
        return httpx.Response(
            200,
            json={
                "items": [kgup_row(number - 1)],
                "page": {"number": number, "size": 1, "total": 24 if number == 1 else 23},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD, page_size=1)
        with pytest.raises(EpiasError, match="invalid_epias_pagination"):
            client.first_kgup(ORG, UNIT, DAY)


def test_discovery_refuses_partial_catalogs_and_unrequested_org_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        if url == f"{BASE_URL}/organization-list":
            return httpx.Response(
                200, json={"items": [{"organizationId": 1}, {"organizationId": 2}]}
            )
        if url == f"{BASE_URL}/uevcb-list-bulk":
            return httpx.Response(200, json={"items": [{"id": UNIT, "eic": EIC, "orgId": ORG + 1}]})
        return httpx.Response(200, json={"items": [], "page": {"total": 1}})

    monkeypatch.setattr("pyracast.epias.MAX_SCHEDULE_ORGANIZATIONS", 1)
    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD)
        with pytest.raises(EpiasError, match="epias_schedule_discovery_budget_exceeded"):
            client.schedule_organizations(DAY)
        with pytest.raises(EpiasError, match="epias_schedule_identity_mismatch"):
            client.bulk_schedule_units((ORG,), DAY)
        with pytest.raises(EpiasError, match="invalid_epias_schedule_identity"):
            client.bulk_schedule_units((ORG, ORG), DAY)
        with pytest.raises(EpiasError, match="invalid_epias_pagination"):
            client.pms_schedule_units(13, DAY)
