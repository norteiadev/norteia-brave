"""#151: a UF listing over TA's 10000-result cap is swept per attraction category."""

import json

import fakeredis
import httpx
import pytest
import respx

from brave.domains.tripadvisor import sweep_progress
from brave.domains.tripadvisor.atrativos import TripAdvisorAtrativosIngest
from brave.shared.exceptions import SourceSchemaError
from tests.unit.domains.tripadvisor.test_pagination import _flex_card, _gql_envelope, _make_client

_GQL = "https://www.tripadvisor.com.br/data/graphql/ids"


def _route(request) -> tuple[str, list]:
    params = json.loads(request.content)[0]["variables"]["request"]["routeParameters"]
    return params["pagee"], params["filters"]


def _capped_page() -> list:
    body = _gql_envelope([_flex_card(1, "Alpha")])
    result0 = body[0]["data"]["Result"][0]
    result0["totalResults"] = 10000
    result0["filters"] = {
        "availableFilterGroups": [
            {"filters": [
                {"name": "other", "values": [{"value": "9"}]},
                {"name": "category", "values": [{"value": "47"}, {"value": "57"}]},
            ]}
        ]
    }  # fmt: skip
    return body


@pytest.mark.asyncio
async def test_capped_listing_records_categories_and_filters_by_category():
    client = _make_client()
    client._config.page_throttle_seconds = 0.0  # type: ignore[attr-defined]
    seen: list[list] = []

    def handler(request):
        pagee, filters = _route(request)
        seen.append(filters)
        if filters or pagee != "0":
            return httpx.Response(200, json=_gql_envelope([]))
        return httpx.Response(200, json=_capped_page())

    with respx.mock:
        respx.post(_GQL).mock(side_effect=handler)
        async for _ in client.fetch_attractions_paginated_gql(303598, max_pages=1):
            pass
        async for _ in client.fetch_attractions_paginated_gql(303598, category="47"):
            pass

    assert client.capped_categories == {303598: ["47", "57"]}
    assert seen == [[], [{"id": "category", "value": ["47"]}]]


@pytest.mark.asyncio
async def test_soft_fail_at_the_cap_ends_the_listing():
    client = _make_client()
    client._config.page_throttle_seconds = 0.0  # type: ignore[attr-defined]
    body = [{"data": {"Result": [{"status": {"success": False}, "sections": []}]}}]

    with respx.mock:
        route = respx.post(_GQL).mock(return_value=httpx.Response(200, json=body))
        pages = [p async for p in client.fetch_attractions_paginated_gql(303598, start_page=334)]

    assert pages == []
    assert route.call_count == 1  # no retries: the cap is the end, not a transient


class _FakeClient:
    """Unfiltered page 1 reports the cap; each category has two pages."""

    def __init__(self, codes: list[str] | None = None):
        self.codes = ["47", "57"] if codes is None else codes  # [] = capped, no codes
        self.capped = True
        self.capped_categories: dict[int, list[str]] = {}
        self.calls: list[tuple[int, str | None]] = []

    async def fetch_attractions_paginated_gql(
        self, geo_id, start_page=1, max_pages=334, category=None
    ):
        self.calls.append((start_page, category))
        if category is None:
            if self.capped:
                self.capped_categories[geo_id] = self.codes
            for page in range(start_page, min(start_page + max_pages, 3)):
                yield (page - 1) * 30, [{"locationId": page}]
            return
        for page in range(start_page, 3):
            yield (page - 1) * 30, [{"locationId": f"{category}-{page}"}]


async def _walk(start_page=1, start_category=None, fake=None):
    ingest = TripAdvisorAtrativosIngest.__new__(TripAdvisorAtrativosIngest)
    fake = fake or _FakeClient()
    ingest._client = fake  # type: ignore[assignment]
    out = [
        (cat, off // 30 + 1)
        async for cat, off, _ in ingest._listing(303598, start_page, start_category)
    ]
    return out, fake.calls


@pytest.mark.asyncio
async def test_capped_uf_switches_to_categories_after_page_one():
    pages, calls = await _walk()
    assert pages == [(None, 1), ("47", 1), ("47", 2), ("57", 1), ("57", 2)]
    assert calls == [(1, None), (1, "47"), (1, "57")]


@pytest.mark.asyncio
async def test_resume_in_category_mode_starts_at_the_stored_category_and_page():
    pages, calls = await _walk(start_page=2, start_category="57")
    assert pages == [("57", 2)]
    assert calls == [(1, None), (2, "57")]  # page 1 only to learn the codes


def test_uf_cursor_carries_the_category():
    rc = fakeredis.FakeRedis()
    sweep_progress.record_uf_page(rc, "SP", 12, 71, "47")
    assert rc.hget("brave:ta:sweep:uf_pages", "SP") == b"c47:12/71"
    assert sweep_progress.get_uf_resume_page(rc, "SP") == 12
    assert sweep_progress.get_uf_resume_category(rc, "SP") == "47"
    sweep_progress.record_uf_page(rc, "RJ", 5, 269)
    assert sweep_progress.get_uf_resume_category(rc, "RJ") is None
    assert sweep_progress.get_uf_resume_page(rc, "RJ") == 5


@pytest.mark.asyncio
async def test_capped_without_category_codes_fails_instead_of_ending_the_uf():
    with pytest.raises(SourceSchemaError):
        await _walk(fake=_FakeClient(codes=[]))


@pytest.mark.asyncio
async def test_resume_when_no_longer_capped_lists_the_whole_uf():
    fake = _FakeClient()
    fake.capped = False
    pages, calls = await _walk(start_page=2, start_category="57", fake=fake)
    assert pages == [(None, 1), (None, 2)]
    assert calls == [(1, None), (1, None)]


@pytest.mark.asyncio
async def test_resume_in_a_category_ta_dropped_walks_every_category_from_page_one():
    pages, _ = await _walk(start_page=2, start_category="99")
    assert pages == [("47", 1), ("47", 2), ("57", 1), ("57", 2)]
