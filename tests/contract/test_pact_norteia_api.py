"""Pact consumer contract test for NorteiaApiClient → norteia-api (CNTR-01, D-16).

Consumer: norteia-brave
Provider: norteia-api

Freezes the Mar push shape (D-16) so the external Laravel norteia-api repo can build
its provider verification against this contract. The contract is cheap-early /
expensive-late.

pact-python 3.x API (pact-python 3.4.0):
  - `from pact import Pact`  — Pact is at the top-level pact package (NOT pact.v3)
  - pact.upon_receiving(desc) → HttpInteraction fluent builder
  - pact.serve() → PactServer context manager (mock.url is a yarl.URL object)
  - pact.write_file(directory) → writes Pact JSON contract artifact

Note on interaction model: pact-python 3.x accumulates interactions on a Pact object.
Interactions must be defined before entering serve(). Each interaction creates a new
Pact, serves it, makes the call, then writes. We use one Pact per test function to avoid
interaction state pollution across tests.

Contract interactions (bodies built by build_push_payload — F53):
  1. "a valid destination Mar push" — POST /destinations with full Pact shape → 200
  2. "idempotent re-push of same source_ref" — same endpoint + payload → 200 (upsert)
  3. attraction pushes, one per lane shape (TA per-UF enriched, TA bulk, Places, and one
     carrying the editorial columns of the blog lane) → 200
  4. "an editorial destination push" — the editorial destination outbox → 200

After the tests run, the combined Pact JSON file is written.
"""

import asyncio
import json
import pathlib
from types import SimpleNamespace

import pytest

# pact-python 3.4.0 — Pact is at the top-level package, not pact.v3
from pact import Pact  # type: ignore[import-untyped]

from brave.clients.norteia_api import NorteiaApiClient
from brave.core.mar.publication import editorial_destination_payload
from brave.core.mar.service import attraction_aliases, build_push_payload, display_name
from brave.core.models import EditorialDestination

# ---------------------------------------------------------------------------
# Pact output directory
# ---------------------------------------------------------------------------

PACT_DIR = pathlib.Path(__file__).parent / "pacts"
PACT_DIR.mkdir(exist_ok=True)

# ---------------------------------------------------------------------------
# Fixture payloads — BUILT BY build_push_payload, never hand-written (F53)
# ---------------------------------------------------------------------------

# Flat ingestion contract (norteia-api is the source of truth for shape). Territory
# resolves by municipio_ibge → municipalities.ibge_code; the parent destino rides in
# `destino` for resolve-or-create; Google Places enrichment rides in `place` (lands in
# the separate attraction_place_details table). Provenance is flattened per-criterion.
#
# The bodies below come from the real build_push_payload over in-memory Mar/Rio stubs, one
# per lane shape, so a regression in the producer changes the frozen contract instead of
# passing next to a stale literal. The stubs mirror what each lane leaves in the canonical.

_BREAKDOWN = {
    "origem": 30.0, "completude": 20.0, "corroboracao": 20.0,
    "atualidade": 12.0, "validacao_humana": 8.0,
}

_RAW_HOURS = [
    "Monday: 8:00 AM – 6:00 PM",
    "Tuesday: 8:00 AM – 6:00 PM",
    "Wednesday: 8:00 AM – 6:00 PM",
    "Thursday: 8:00 AM – 6:00 PM",
    "Friday: 8:00 AM – 6:00 PM",
    "Saturday: 8:00 AM – 12:00 PM",
    "Sunday: Closed",
]


def _payload(
    entity_type: str,
    source_ref: str,
    canonical: dict,
    uf: str,
    score: float,
    push_hash: str | None = None,
) -> dict:
    mar = SimpleNamespace(
        push_hash=push_hash,
        entity_type=entity_type,
        source_ref=source_ref,
        canonical=canonical,
        provenance={"score_breakdown": _BREAKDOWN},
        reliability_score=score,
    )
    return build_push_payload(mar, SimpleNamespace(uf=uf))


# Destino IBGE (ensure_destino → Mar).
DESTINATION_PAYLOAD = _payload(
    "destination",
    "ibge:BA:2927408",
    {"name": "Porto Seguro", "municipio": "Porto Seguro", "ibge_code": "2927408",
     # Mapa do Turismo Brasileiro. Frozen because the API has to declare a rule for it:
     # an unvalidated key is dropped by $request->validated() with no error.
     "participates_mtur": True},
    "BA",
    87.5,
)

# TA's English name, replaced by Google's pt-BR one: TA's name rides as an alias (#193).
_FUMACA = {"name": "Fumaca Waterfall", "google_name": "Cachoeira da Fumaca"}

# TripAdvisor per-UF lane, fully enriched (Places + description + distrito + aliases).
ATTRACTION_PAYLOAD = _payload(
    "attraction",
    "tripadvisor:attraction:2408107",
    {
        "name": display_name(_FUMACA),
        "aliases": attraction_aliases(_FUMACA),
        "category": "Cachoeiras",  # C6: the card category becomes `type`
        "municipio": "Palmeiras",
        "municipio_id": "2923308",
        "parent_source_ref": "ibge:BA:2923308",
        "descricao_editorial": "Uma das quedas d'agua mais altas do Brasil, no coracao da Chapada.",
        "lat": -12.6,
        "lon": -41.4,
        "address": "Vale do Capao, s/n, Palmeiras - BA",
        "phone": "+55 73 99999-0001",  # celular → whatsapp
        "website": "https://example.com",
        "google_place_id": "ChIJexample_place_id",
        "weekday_text": _RAW_HOURS,
        "price_level": "PRICE_LEVEL_MODERATE",
        "signal": {"business_status": "OPERATIONAL", "reviews_recent_count": 12},
        "distrito_name": "Caete-Acu",
        "distrito_code": "292330810",
        "distrito_municipio_ibge": "2923308",
        "distrito_source": "places_admin_area_level_3",
    },
    "BA",
    90.0,
)

# TripAdvisor bulk_national lane, not yet enriched: no parent_source_ref (the destino falls
# back to the Rio's UF — never "ibge:attraction:…"), no Google data (no `place` block).
ATTRACTION_BULK_PAYLOAD = _payload(
    "attraction",
    "tripadvisor:attraction:311069",
    {
        "name": "Praia do Espelho",
        "category": "Praias",
        "municipio": "Porto Seguro",
        "municipio_id": "2925303",
        "parent_source_ref": None,
    },
    "BA",
    86.0,
)

# Places discovery lane: lane tipo, landline → telefone, instagram at the top level.
ATTRACTION_PLACES_PAYLOAD = _payload(
    "attraction",
    "places:BA:ChIJplaces_lane",
    {
        "name": "Museu de Arte da Bahia",
        "tipo": "museu",
        "municipio": "Salvador",
        "municipio_id": "2927408",
        "parent_source_ref": "ibge:BA:2927408",
        "phone": "+55 71 3117-6900",
        "instagram": "@museudeartedabahia",
        "website": "https://mab.example",
        "google_place_id": "ChIJplaces_lane",
    },
    "BA",
    91.0,
)

# Editorial (blog) lane: the stable columns resolved into canonical["editorial"] ride flat;
# only filled ones (the volatile price here is never pushed).
ATTRACTION_EDITORIAL_PAYLOAD = _payload(
    "attraction",
    "tripadvisor:attraction:2400001",
    {
        "name": "Santuario de Sao Jose de Anchieta",
        "category": "Igrejas",
        "municipio": "Anchieta",
        "municipio_id": "3200409",
        "parent_source_ref": "ibge:ES:3200409",
        "lat": -20.8031,
        "lon": -40.6525,
        "editorial": {
            "curiosities": "Conjunto do seculo XVI ligado ao padre Anchieta, fundador da povoacao.",
            "how_to_get_there": "Fica no centro, a cerca de 1h40 do aeroporto de Vitoria pela ES-060.",
            "local_infrastructure": "Tem museu, loja e estacionamento ao lado.",
            "tips": "Combine a visita com a praia de Castelhanos, ali perto.",
            "accessibility": "Rampa na entrada principal.",
            "price": "R$ 10",
        },
    },
    "ES",
    88.0,
)

# A re-push of an attraction that already reached the API (push_hash) whose editorial columns
# lost their claim: the API ignores a null on these columns ("never erase what the row has"), so
# the columns ride listed in `editorial_cleared` (distinct names among the five editorial
# columns, no value for them in the same payload) and the API zeroes exactly those.
ATTRACTION_EDITORIAL_CLEARED_PAYLOAD = _payload(
    "attraction",
    "tripadvisor:attraction:2400001",
    {
        "name": "Santuario de Sao Jose de Anchieta",
        "category": "Igrejas",
        "municipio": "Anchieta",
        "municipio_id": "3200409",
        "parent_source_ref": "ibge:ES:3200409",
        "lat": -20.8031,
        "lon": -40.6525,
        "editorial": {
            "curiosities": "Conjunto do seculo XVI ligado ao padre Anchieta, fundador da povoacao.",
            "how_to_get_there": None,
            "tips": None,
        },
    },
    "ES",
    88.0,
    push_hash="already-pushed",
)

# The editorial destination outbox (destinations are not in Mar): required keys + only the
# filled editorial columns — the API upserts by source_ref and an explicit null OVERWRITES.
DESTINATION_EDITORIAL_PAYLOAD = editorial_destination_payload(
    EditorialDestination(
        source_ref="ibge:ES:3200409",
        uf="ES",
        municipio_ibge="3200409",
        tourist_name="Anchieta",
        fields={
            "best_time_to_visit": "Verao para praia; fora da temporada ha menos gente.",
            "seasonality": ["Outubro a janeiro: periodo chuvoso", "Maio a agosto: mais seco"],
            "how_to_get_there": "Cerca de 1h40 do aeroporto de Vitoria pela ES-060 e BR-101.",
            "recommended_duration": "2 a 3 dias",
            "tips": "Iriri e mais agitada; Ubu e mais calma.",
            "estimated_spending_range": "Medio",
            "predominant_audience_profile": "Familias e quem busca praia com historia.",
            "pace_profile": "equilibrado",
            "connectivity_level": "Boa no centro",
        },
    )
)

# A re-push of a destination the API already holds (push_hash) whose columns lost their claim
# (e.g. the Mtur how_to_get_there after the 2026-12-01 reimport): the columns ride listed in
# `editorial_cleared`, never as null (a null OVERWRITES on the destination ingest).
DESTINATION_EDITORIAL_CLEARED_PAYLOAD = editorial_destination_payload(
    EditorialDestination(
        source_ref="ibge:ES:3200409",
        uf="ES",
        municipio_ibge="3200409",
        tourist_name="Anchieta",
        fields={
            "connectivity_level": "Telefonia: Boa; Internet: Regular",
            "how_to_get_there": None,
            "description": None,
        },
        push_hash="already-pushed",
    ),
    cleared_enabled=True,  # editorial_destination_cleared_enabled: off until norteia-api#306
)

# Every key norteia-api's IngestAttractionRequest / IngestDestinationRequest validates. A key
# outside this set is silently DROPPED by $request->validated() — no 422, just lost data.
_API_ATTRACTION_KEYS = {
    "source_ref", "source", "name", "type", "municipio_ibge", "description", "latitude",
    "longitude", "address", "instagram", "whatsapp", "telefone", "website", "opening_hours",
    "accessibility", "how_to_get_there", "tips", "safety_alerts", "local_infrastructure",
    "curiosities", "reliability_score", "provenance", "visibility", "published_at",
    "destino", "place", "editorial_cleared", "aliases",
}
_API_DESTINO_KEYS = {"source_ref", "source", "tourist_name", "municipio_ibge",
                     "reliability_score", "provenance"}
_API_PLACE_KEYS = {
    "place_id", "business_status", "opening_hours", "price_level", "reviews_recent_count",
    "distrito_code", "distrito_name", "distrito_municipio_ibge", "subdistrito_name",
    "subdistrito_code", "distrito_source",
}
_API_DESTINATION_KEYS = {
    "source_ref", "source", "tourist_name", "slug", "municipio_ibge", "description",
    "reliability_score", "provenance", "participates_mtur", "visibility", "published_at",
    # editorial columns (IngestDestinationRequest, norteia-api origin/develop)
    "best_time_to_visit", "seasonality", "how_to_get_there", "recommended_duration", "tips",
    "estimated_spending_range", "predominant_audience_profile", "pace_profile",
    "connectivity_level", "safety_alerts", "aliases",
    # the Mtur columns (F1), already in IngestDestinationRequest
    "offer_type", "latitude", "longitude", "estimated_hotel_capacity",
}
# Keys Brave sends that the destination ingest does NOT validate yet: Laravel drops them (no 422,
# but nothing cleared). editorial_cleared on the destination: norteia-api#306 (F2).
_API_DESTINATION_KEYS_PENDING = {"editorial_cleared"}


# ---------------------------------------------------------------------------
# Test 1: Valid destination Mar push
# ---------------------------------------------------------------------------


@pytest.mark.enable_socket  # pact-python mock server binds to localhost
def test_push_destination_contract():
    """Pact: norteia-brave POSTs destination Mar payload → 200 with id + source_ref."""
    pact = Pact("norteia-brave", "norteia-api")
    (
        pact.upon_receiving("a valid destination Mar push")
        .with_request("POST", "/api/internal/territorial/destinations")
        .with_header("Authorization", "Bearer test-service-token")
        .with_body(DESTINATION_PAYLOAD)
        .will_respond_with(200)
        .with_body({"id": 42, "created": True})
    )

    with pact.serve() as mock:
        client = NorteiaApiClient(base_url=str(mock.url), service_token="test-service-token")

        async def _run():
            async with client as c:
                return await c.push_destination(DESTINATION_PAYLOAD)

        result = asyncio.run(_run())

    pact.write_file(str(PACT_DIR))

    assert "id" in result
    assert result["created"] is True


# ---------------------------------------------------------------------------
# Test 2: Idempotent re-push (same source_ref → 200 again, upsert)
# ---------------------------------------------------------------------------


@pytest.mark.enable_socket  # pact-python mock server binds to localhost
def test_push_destination_idempotent_contract():
    """Pact: Calling push_destination twice with the same source_ref → 200 both times.

    norteia-api performs an idempotent upsert by source_ref (D-15).
    """
    pact = Pact("norteia-brave", "norteia-api")
    (
        pact.upon_receiving("idempotent re-push of same source_ref")
        .with_request("POST", "/api/internal/territorial/destinations")
        .with_header("Authorization", "Bearer test-service-token")
        .with_body(DESTINATION_PAYLOAD)
        .will_respond_with(200)
        .with_body({"id": 42, "created": False})
    )

    with pact.serve() as mock:
        client = NorteiaApiClient(base_url=str(mock.url), service_token="test-service-token")

        async def _run():
            async with client as c:
                return await c.push_destination(DESTINATION_PAYLOAD)

        result = asyncio.run(_run())

    pact.write_file(str(PACT_DIR))

    assert "id" in result


# ---------------------------------------------------------------------------
# Test 3: Valid attraction Mar push — one interaction per lane shape
# ---------------------------------------------------------------------------


@pytest.mark.enable_socket  # pact-python mock server binds to localhost
@pytest.mark.parametrize(
    ("description", "payload"),
    [
        ("a valid attraction Mar push", ATTRACTION_PAYLOAD),
        ("a TripAdvisor bulk attraction Mar push (no place, UF-derived destino)",
         ATTRACTION_BULK_PAYLOAD),
        ("a Places-lane attraction Mar push", ATTRACTION_PLACES_PAYLOAD),
        ("an attraction Mar push carrying the editorial columns", ATTRACTION_EDITORIAL_PAYLOAD),
        ("an attraction Mar push clearing editorial columns",
         ATTRACTION_EDITORIAL_CLEARED_PAYLOAD),
    ],
)
def test_push_attraction_contract(description, payload):
    """Pact: norteia-brave POSTs attraction Mar payload → 200 with id + source_ref."""
    pact = Pact("norteia-brave", "norteia-api")
    (
        pact.upon_receiving(description)
        .with_request("POST", "/api/internal/territorial/attractions")
        .with_header("Authorization", "Bearer test-service-token")
        .with_body(payload)
        .will_respond_with(200)
        .with_body({"id": 99, "created": True})
    )

    with pact.serve() as mock:
        client = NorteiaApiClient(base_url=str(mock.url), service_token="test-service-token")

        async def _run():
            async with client as c:
                return await c.push_attraction(payload)

        result = asyncio.run(_run())

    pact.write_file(str(PACT_DIR))

    assert "id" in result
    assert result["created"] is True


@pytest.mark.parametrize(
    "payload",
    [ATTRACTION_PAYLOAD, ATTRACTION_BULK_PAYLOAD, ATTRACTION_PLACES_PAYLOAD,
     ATTRACTION_EDITORIAL_PAYLOAD, ATTRACTION_EDITORIAL_CLEARED_PAYLOAD],
)
def test_every_produced_attraction_key_is_one_the_api_validates(payload):
    assert set(payload) <= _API_ATTRACTION_KEYS

    assert set(payload.get("destino", {})) <= _API_DESTINO_KEYS
    assert set(payload.get("place", {})) <= _API_PLACE_KEYS
    assert None not in payload.get("place", {}).values()  # F93: no null place keys


def test_the_attraction_interaction_carries_the_names_it_replaced():
    assert ATTRACTION_PAYLOAD["name"] == "Cachoeira da Fumaca"
    assert ATTRACTION_PAYLOAD["aliases"] == ["Fumaca Waterfall"]
    assert "aliases" not in ATTRACTION_BULK_PAYLOAD


def test_every_produced_destination_key_is_one_the_api_validates():
    assert set(DESTINATION_PAYLOAD) <= _API_DESTINATION_KEYS
    assert set(DESTINATION_EDITORIAL_PAYLOAD) <= _API_DESTINATION_KEYS
    assert set(DESTINATION_EDITORIAL_CLEARED_PAYLOAD) <= (
        _API_DESTINATION_KEYS | _API_DESTINATION_KEYS_PENDING
    )


# ---------------------------------------------------------------------------
# Test 4: the editorial destination outbox (POST /destinations with editorial columns)
# ---------------------------------------------------------------------------


@pytest.mark.enable_socket  # pact-python mock server binds to localhost
@pytest.mark.parametrize(
    ("description", "payload"),
    [
        ("an editorial destination push", DESTINATION_EDITORIAL_PAYLOAD),
        ("an editorial destination push clearing columns", DESTINATION_EDITORIAL_CLEARED_PAYLOAD),
    ],
)
def test_push_editorial_destination_contract(description, payload):
    """Pact: the editorial destination push upserts by source_ref → 200."""
    pact = Pact("norteia-brave", "norteia-api")
    (
        pact.upon_receiving(description)
        .with_request("POST", "/api/internal/territorial/destinations")
        .with_header("Authorization", "Bearer test-service-token")
        .with_body(payload)
        .will_respond_with(200)
        .with_body({"id": 42, "created": False})
    )

    with pact.serve() as mock:
        client = NorteiaApiClient(base_url=str(mock.url), service_token="test-service-token")

        async def _run():
            async with client as c:
                return await c.push_destination(payload)

        result = asyncio.run(_run())

    pact.write_file(str(PACT_DIR))

    assert "id" in result


def test_editorial_payloads_carry_only_filled_stable_columns():
    editorial = {"curiosities", "how_to_get_there", "local_infrastructure", "tips", "accessibility"}
    assert editorial <= set(ATTRACTION_EDITORIAL_PAYLOAD)
    assert "price" not in ATTRACTION_EDITORIAL_PAYLOAD  # volatile: held, never pushed
    assert "editorial" not in ATTRACTION_EDITORIAL_PAYLOAD
    assert None not in DESTINATION_EDITORIAL_PAYLOAD.values()  # a null would OVERWRITE
    assert DESTINATION_EDITORIAL_PAYLOAD["source"] == "ibge"
    assert isinstance(DESTINATION_EDITORIAL_PAYLOAD["seasonality"], list)
    assert "safety_alerts" not in DESTINATION_EDITORIAL_PAYLOAD


def test_a_cleared_editorial_column_is_listed_never_sent_as_null() -> None:
    p = ATTRACTION_EDITORIAL_CLEARED_PAYLOAD
    assert p["editorial_cleared"] == ["how_to_get_there", "tips"]
    assert not {"how_to_get_there", "tips"} & set(p)  # listed + value in one payload is a 422
    assert p["curiosities"] and "accessibility" not in p  # filled / never filled


def test_a_cleared_destination_column_is_listed_never_sent_as_null() -> None:
    p = DESTINATION_EDITORIAL_CLEARED_PAYLOAD
    assert p["editorial_cleared"] == ["description", "how_to_get_there"]
    assert not {"description", "how_to_get_there"} & set(p) and None not in p.values()
    assert p["connectivity_level"] == "Telefonia: Boa; Internet: Regular"


def test_lane_shapes_carry_the_contract_fixes():
    assert ATTRACTION_PAYLOAD["type"] == "cachoeira"
    assert ATTRACTION_BULK_PAYLOAD["type"] == "praia"
    assert ATTRACTION_BULK_PAYLOAD["destino"]["source_ref"] == "ibge:BA:2925303"  # F43
    assert "place" not in ATTRACTION_BULK_PAYLOAD  # F93
    assert ATTRACTION_PLACES_PAYLOAD["telefone"] and not ATTRACTION_PLACES_PAYLOAD["whatsapp"]
    assert ATTRACTION_PLACES_PAYLOAD["instagram"] == "@museudeartedabahia"
    for p in (DESTINATION_PAYLOAD, ATTRACTION_PAYLOAD, ATTRACTION_BULK_PAYLOAD):
        assert "visibility" not in p  # F47: a re-push never undoes an API-side hide


# ---------------------------------------------------------------------------
# Post-all: Verify Pact JSON file and structure
# ---------------------------------------------------------------------------


def test_pact_file_written_and_valid():
    """Verify the Pact JSON file was written and contains correct consumer/provider."""
    pact_file = PACT_DIR / "norteia-brave-norteia-api.json"
    assert pact_file.exists(), (
        f"Pact file not found at {pact_file}. "
        "Run tests in order — test_push_destination_contract must run first."
    )

    data = json.loads(pact_file.read_text())
    assert data["consumer"]["name"] == "norteia-brave", (
        f"Expected consumer norteia-brave, got {data['consumer']}"
    )
    assert data["provider"]["name"] == "norteia-api", (
        f"Expected provider norteia-api, got {data['provider']}"
    )
    interactions = data.get("interactions", [])
    assert len(interactions) >= 2, (
        f"Expected at least 2 Pact interactions, got {len(interactions)}"
    )
