"""PlacesEnrichmentAgent — enriches a TA atrativo with Google Places signals.

Sub-state transition: description_enriched → places_enriched.

The TripAdvisor lane never enters the Places FSM chain (discovery → contacts →
signals), so its atrativos never get Google ``weekday_text`` (opening hours) nor a
Google ``business_status`` / review-recency liveness signal. This agent — the TA-lane
counterpart of ``DescriptionEnrichmentAgent`` — resolves the atrativo to a Google
place_id (Places Text Search), fetches Place Details, and persists:

  - ``weekday_text``       : opening hours → flows Rio→Mar→push (norteia-api gains hours).
  - ``atualidade_value``   : max(existing TA recency, Google review recency) — a recent
                             Google review BOOSTS the score, never lowers it.
  - ``most_recent_review_at``: the most-recent review date across TA + Google — lets the
                             promote_to_mar 90-day recency backstop pass (a recent Google
                             review confirms the place is operating → eligible for Mar).
  - ``place_id_cache``     : the resolved place_id, so a re-run (or a future refresh — none
                             exists yet) skips Text Search (only the Details SKU is re-spent).
  - ``google_fetched_at``  : when the Google content above was fetched — the age a ToS TTL
                             gate / refresh needs (Places content may only be cached ≤30 days).

Liveness posture (operator decision): a recent Google review is a POSITIVE boost; its
ABSENCE does NOT route to DLQ (the TA signals are kept). The one hard rule is
``business_status`` CLOSED_* → descarte, and only on a confident match (we only fetch
Place Details for a place we matched by name + proximity).

Graceful degradation (mirrors DescriptionEnrichmentAgent): no confident match, empty
Text Search, or ANY external failure keeps the TA floor (no Google keys written), still
advances sub_state + re-scores — a scraper/API defect can never strand the record.
``google_enriched`` is written ONLY after Places really answered (a match or a conclusive
no-match): an external failure, the offline NullPlacesClient, or a budget/balance stop
(CostGuardError / ProviderBalanceError — propagated so the caller pauses) leave it unset,
so a later pass (the TA backfill, the FSM sweeper) retries the record.

D-18 boundary: no imports from other domains or brave.tasks.
"""

from __future__ import annotations

import inspect
import math
import uuid
from collections import Counter
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog
from celery.exceptions import SoftTimeLimitExceeded
from rapidfuzz import fuzz
from sqlalchemy import select
from sqlalchemy.orm import Session

from brave.clients.base import DEFAULT_ANTHROPIC_MODEL
from brave.clients.hybrid_places import ApifyBatchFailedError, ApifyNoResultError
from brave.clients.null_places import NullPlacesClient
from brave.clients.places import (
    USD_DETAILS_ENTERPRISE,
    USD_DETAILS_ENTERPRISE_ATMOSPHERE,
    USD_TEXT_SEARCH_PRO,
    _normalize_name,
)
from brave.config.settings import ScoreConfig
from brave.core.models import AtrativoBusca, Municipio
from brave.core.rio.dedup import resolve_place_twins
from brave.core.rio.normalize import normalize_name
from brave.core.rio.persist import persist_normalized
from brave.core.rio.routing import STICKY_DLQ_REASONS, route_by_score
from brave.domains.places.copywriter import (
    CASCADE_MODEL,
    CascadeResult,
    TourismCopywriter,
    local_hint,
)
from brave.domains.places.schemas import SignalResult
from brave.domains.places.signal_agent import (
    CLOSED_STATUSES,
    TEMPORARILY_CLOSED,
    TEMPORARILY_CLOSED_REASON,
    _compute_atualidade,
    _is_recent_review,
    _merged_recency,
)
from brave.observability.audit import write_audit
from brave.observability.record_events import record_event
from brave.shared.exceptions import CostGuardError, ProviderBalanceError
from brave.shared.ibge_distritos import resolve_distrito
from brave.shared.market_name import is_market_name
from brave.shared.municipio_endereco import apply_address_municipio, judge_address_municipio

if TYPE_CHECKING:
    from brave.clients.base import LLMClientProtocol, PlacesClientProtocol
    from brave.core.models import RioRecord
    from brave.shared.ibge_distritos import IbgeDistrito

# completude ceiling once a descricao_editorial is written (mirrors the old
# DescriptionEnrichmentAgent degrau: 75 floor → 90 with description).
_COMPLETUDE_WITH_DESCRIPTION: float = 90.0

# How many times the copywriter may be re-attempted on a record that never got prose.
# WHY a bounded count and not a boolean: TourismCopywriter.write swallows every failure and
# returns None, so "description absent" alone re-arms the backfill pass forever (a provider
# outage or cost-guard trip would re-spend an LLM call + re-score on EVERY sweep, for every
# already-enriched atrativo). A permanent "failed once, never again" marker re-creates the
# opposite bug — a transient outage would block backfill for good. A small bounded count is
# the only shape that is both. Operators clear ``descricao_attempts`` to re-arm.
# NOT counted: a CostGuardError (raised before dispatch, zero spend) or a 429 that outlived
# the retries (a quota wall, not a verdict) — see run().
_MAX_DESCRIPTION_ATTEMPTS: int = 3

logger = structlog.get_logger(__name__)

# Never swallowed by the "a Places defect keeps the TA floor" catch-alls: each one means
# "stop and pause the caller", not "this record had no Google data".
_PROPAGATE: tuple[type[BaseException], ...] = (
    ProviderBalanceError,
    CostGuardError,
    SoftTimeLimitExceeded,
)

# rapidfuzz token_set_ratio cutoff for a Text Search result name vs the atrativo name.
# Below this the candidate is rejected — never write a wrong-place's hours/reviews onto a
# canonical record (mirrors DescriptionEnrichmentAgent's município guard posture).
_NAME_MATCH_THRESHOLD: int = 85

# Google's own marker for an administrative / geographic entity (município, bairro,
# sublocalidade). Such a place carries NONE of the fields this agent came for — no hours,
# no reviews, no business_status — yet it clears both the name and the distance guard with
# room to spare, because it sits at the atrativo's own coordinates and shares its name.
#
# Measured (docs/poc/places-extra-fields-spike.auto.raw.json, 15 atrativos): the 3 broken
# matches — Centro Histórico de Paraty (sublocality_level_1), Convento da Penha
# (neighborhood), Praia dos Carneiros (locality) — ALL carried "political"; the 12 good ones
# carried none. Separation 15/15, so a single marker does the whole job.
#
# WHY "political" and not a list of the three types seen: "political" is the taxonomy's own
# class for these, so it also covers geographic types we have not sampled yet.
#
# WHY not the inverse rule ("require establishment"), which separates the same 15/15: it
# fails CLOSED. If Google ever stops emitting the legacy "establishment" type, EVERY atrativo
# silently stops being enriched. "political" fails OPEN — a taxonomy change degrades to
# today's behaviour instead of to zero.
#
# NOT rejected: "beach" / "natural_feature". Praia de Camburi resolved to
# ["beach","natural_feature","establishment"] and DID return an editorialSummary — a natural
# feature is a legitimate atrativo, only the administrative entity is not.
_GEOGRAPHIC_TYPE_MARKER: str = "political"

# Match radius around the município SEAT for a record with no coords of its own. Wide
# because big rural municípios put real atrativos far from the seat (Chapada falls sit
# 60+ km from São João d'Aliança's) and border parks sit in the next município (Terra
# Ronca, ~40 km); the same-name mismatches it must reject were all 190+ km away.
_SEAT_RADIUS_KM: float = 80.0

# The hybrid picks within the same radius _best_match then checks: TA's own pin is often off
# by kilometres (RO 10/2026: a 2 km pick missed 11 places Google mode matched, 2.9-20 km from
# TA's point — Casa de Rondon 3.7, Parque Natural de Porto Velho 6.8); the name check
# validates the pick.

# Hybrid: a pick within _NEAR_KM of the record's own point passes at a lower name score —
# Google often names the same building differently (RO 10/2026, all ≤0.4 km: Palácio Getúlio
# Vargas = "Palácio Presidente Vargas" 78, Museu da EFMM = "Complexo Madeira-Mamoré" 76,
# Arquidiocese 83). The wrong picks there scored ≤64.
_NEAR_KM: float = 0.5
_NEAR_NAME_MATCH_THRESHOLD: int = 75

# Radius from a Text Search result's own coords to the nearest município seat of the UF, for
# a result whose addressComponents name no município (AL 10/2026: "Farol - Ponta Verde"
# came with only the state). Same radius the TA ingest gives a Nominatim point.
_COORDS_SEAT_RADIUS_KM: float = 50.0

# Share of the in-UF results (each with a resolved município) that must agree for locate()'s
# município consensus. Unanimity let one outlier drop "Praia de Pratagi" (AL 10/2026).
_CONSENSUS_SHARE: float = 2 / 3

# DLQ reason of a business match on a TA attraction card (a steward decides, Step 3).
GOOGLE_TIPO_NEGOCIO_REASON = "google_tipo_negocio"
# DLQ reason of a CLOSED_PERMANENTLY match on a place that does not close (a beach, a river)
# or on a TA attraction card matched to a business: a homonym or a wrong listing (Step 3).
GOOGLE_FECHADO_REVISAO_REASON = "google_fechado_revisao"
# DLQ reason of a TA card the Brave does not categorize as an atrativo: neither its TA
# category (_TA_ATTRACTION_CATEGORY_TERMS) nor Google's types (_PLACE_TYPES) name a place to
# visit (a gas station filed under "Lojas", a convention center). See categoria_nao_confirmada.
CATEGORIA_REVISAO_REASON = "categoria_revisao"
# normalized key: a steward released a categoria_revisao card as an atrativo (liberar-google).
CATEGORIA_LIBERADA_KEY = "categoria_liberada"
# Sticky verdicts categoria_revisao replaces: the record's description is moot until then.
_CATEGORIA_OVERRIDES = frozenset(
    {"no_recent_reviews", "municipio_nao_confirmado", "descricao_nao_fundamentada"}
)
# Reasons that wait for a steward's judgement: no description pass may overwrite them (see
# wants_description / description_candidates_filter); liberar-google releases them.
STEWARD_REVIEW_REASONS = frozenset(
    {GOOGLE_TIPO_NEGOCIO_REASON, GOOGLE_FECHADO_REVISAO_REASON, CATEGORIA_REVISAO_REASON}
)
# normalized key: the place_id a steward confirmed is the right place despite its business
# type (PATCH /dlq/{id}/aceitar-place). Google files Cachoeira Paracupeba as a restaurant.
GOOGLE_TIPO_ACEITO_KEY = "google_tipo_aceito"

# PT-BR wording of Places' business_status for the atrativo's Log tab.
_CLOSED_LABELS: dict[str, str] = {
    "CLOSED_PERMANENTLY": "fechado permanentemente",
}

# Google primaryType of a business, not a place to visit (operator-approved 10/2026 from the
# SE types): Faraó na Praia came from TA as "Praias" and is a restaurant, Ecoville Park
# under "Parques" is a condominium. Agencies are forbidden in Norteia; shopping malls too.
# A store / *_store type matches by suffix. NOT "premise": it is Google's generic "an
# address" type, and it descartou Usina de Xingó and Farol da Ponta Verde (AL 10/2026).
_NOT_ATRATIVO_PRIMARY_TYPES = frozenset({
    "restaurant", "fast_food_restaurant", "cafe", "bar", "pub", "bakery", "food", "deli",
    "condominium_complex", "real_estate_agency",
    "tour_agency", "travel_agency",
    "beauty_salon", "spa", "gym", "sports_club",
    "store", "supermarket",
    "lodging", "hotel",
    "car_dealer", "car_repair", "hospital", "doctor", "school",
})
# A place type anywhere in ``types`` overrides the primaryType: Google files Parque dos
# Falcões (518 TA reviews) as pet_care, yet it is also a tourist_attraction and a park.
# Operator-approved 10/2026: a winery is enotourism, not a business — Google also files it
# under "food", which parked 124 vinícolas (108 in RS) in google_tipo_negocio.
_PLACE_TYPES = frozenset({
    "winery", "vineyard",
    "tourist_attraction", "park", "national_park", "city_park", "museum", "historical_landmark",
    "historical_place", "monument", "beach", "church", "place_of_worship", "nature_preserve",
    "scenic_spot", "cultural_center", "art_gallery", "performing_arts_theater", "zoo",
    "aquarium", "amusement_park", "hiking_area", "island", "lake",
})
# A winery is a place on a winery card, but on a card TA files as a shop ("Lojas", "Bares de
# vinho") it may be the winery's outlet store (Casa do Vinho SC, Ingá Vinhos Finos PE): there
# it confirms nothing and a steward decides (categoria_revisao), not Mar.
_CATEGORY_PLACE_TYPES = _PLACE_TYPES - {"winery", "vineyard"}


# TA card categories (normalized["category"], AttractionsFusion primaryInfo.text) that name a
# place to visit, matched at the start of a "•" segment (_ta_category_starts). A
# business-typed Google match on such a card is a same-name business more often than a
# wrong TA card ("Maragogi Beach" → a restaurant), so it goes to a steward instead of a
# descarte. Tours/shops/food stay out.
_TA_ATTRACTION_CATEGORY_TERMS: tuple[str, ...] = (
    "praia", "museu", "igreja", "catedra", "pontos de interesse", "cachoeira", "parque",
    "monumento", "mirante", "trilha", "locais religiosos", "locais historicos", "ruina",
    "formacoes geologicas", "massas de agua", "natureza", "jardi", "montanha", "caverna",
    "gruta", "ilha", "zoologico", "aquario", "obras arquitetonicas", "ponte", "farol",
    "centros turisticos", "galerias de arte", "teatro", "piscinas naturais",
    # Operator-approved 10/2026: agrotourism and landscape.
    "adegas e vinicolas", "destilarias", "fazendas", "ranchos",
    "farois", "canions", "barragens", "estradas panoramicas", "pieres e calcadoes",
    "observatorios", "florestas", "recifes",
    # Forte do Boldró, teleféricos, Trem do Forró, Barreira do Inferno, Jardim de Maytreia,
    # Recife Antigo / Rua do Bom Jesus (operator 10/2026).
    "deques e torres", "bondes", "ferrovias panoramicas", "locais educativos",
    "locais misteriosos", "areas historicas", "bairros",
)


# TA card categories of a natural place, which never closes for good: Google's
# CLOSED_PERMANENTLY there is a same-name business or a wrong listing (Praia de Parajuru →
# a resort, Rio Cauípe, Cachoeira do Rio Freio — CE 10/2026). Historic sites too: tourists
# visit them as such whatever Google says (operator 10/2026; Gruta do Frei Pedro Palácios).
_TA_NATURE_CATEGORY_TERMS: tuple[str, ...] = (
    "praia", "cachoeira", "massas de agua", "natureza", "mirante", "deques e torres",
    "trilha", "gruta", "caverna", "ilha", "montanha", "formacoes geologicas",
    "piscinas naturais", "locais historicos",
)


def _ta_category_starts(category: Any, terms: tuple[str, ...]) -> bool:
    """A term at the START of a "•" segment of the TA category, accent-folded: a substring
    took "Clubes de praia" (praia) and "Salões de bilhar" (ilha) for places to visit."""
    if not isinstance(category, str):
        return False
    return any(_normalize_name(seg).startswith(terms) for seg in category.split("•"))


def _ta_attraction_category(category: Any) -> bool:
    return _ta_category_starts(category, _TA_ATTRACTION_CATEGORY_TERMS)


def _ta_nature_category(category: Any) -> bool:
    return _ta_category_starts(category, _TA_NATURE_CATEGORY_TERMS)


# Operator-approved 10/2026: an alambique, distillery or adega TA files under "Adegas e
# vinícolas" / "Destilarias" is drinks tourism, though Google calls it a liquor store or bar
# (40 parked in google_tipo_negocio after the winery fix). An adega can also be just a wine
# shop: a plain "store", or a card TA also files under "Lojas…"/"Bares…" (Loja Jolimont,
# Adega Nacional), still goes to a steward.
_TA_DRINKS_CATEGORY_TERMS: tuple[str, ...] = ("adegas e vinicolas", "destilarias")
_TA_SHOP_CATEGORY_TERMS: tuple[str, ...] = ("lojas", "bares")
_DRINKS_TYPES = frozenset({"liquor_store", "bar", "brewery", "winery"})
# Agencies are forbidden in Norteia. An agency match on a place-to-visit card stays with a
# steward (google_tipo_negocio): of the 139 parked 10/2026, ~115 cards ARE the agency (TA
# files "Jeri Tur Brasil" under Parques nacionais) and only ~20 are a place with a same-name
# operator — dropping the match would send the agencies on to a description and Mar.
_AGENCY_TYPES = frozenset({"tour_agency", "travel_agency"})


def _drinks_tourism(category: Any, details: dict[str, Any]) -> bool:
    types = set(details.get("types") or ())
    return (
        _ta_category_starts(category, _TA_DRINKS_CATEGORY_TERMS)
        and not _ta_category_starts(category, _TA_SHOP_CATEGORY_TERMS)
        and bool(_DRINKS_TYPES & types)
        and not _AGENCY_TYPES & types
        and not _is_mall(details)
    )


def categoria_nao_confirmada(canonical_key: str, normalized: dict[str, Any]) -> bool:
    """A TA card the Brave does not categorize as an atrativo: its TA category is not a place
    to visit and Google's types (once fetched) do not name one either. A steward decides
    (categoria_revisao) before any description is paid. Other lanes carry no TA category.
    A steward who accepted the Google match (aceitar-place: a market under "Lojas") already
    said it is one."""
    return (
        canonical_key.startswith("tripadvisor:")
        and not normalized.get(CATEGORIA_LIBERADA_KEY)
        and not normalized.get(GOOGLE_TIPO_ACEITO_KEY)
        and not _ta_attraction_category(normalized.get("category"))
        and not _CATEGORY_PLACE_TYPES.intersection(normalized.get("google_types") or ())
    )


# Google files food and retail under many specific types (pizza_restaurant, coffee_shop,
# clothing_store): match them by suffix. Marietta Delicatessen (deli) reached Mar without it.
_BUSINESS_SUFFIXES = ("_store", "_restaurant", "_shop")


def _business_type(t: str) -> bool:
    return t in _NOT_ATRATIVO_PRIMARY_TYPES or t.endswith(_BUSINESS_SUFFIXES)


def _is_mall(details: dict[str, Any]) -> bool:
    """Operator: malls are never atrativos, park or not. Hybrid details carry no primaryType
    (a Pro field; Essentials only), so there the Essentials ``types`` say it."""
    if details.get("primary_type") == "shopping_mall":
        return True
    return details.get("provider") == "hybrid" and "shopping_mall" in (details.get("types") or ())


def is_mall_match(primary_type: str | None, types: Any) -> bool:
    """The stored match is a mall (operator rule: never accepted). Hybrid details carry no
    primaryType, so there the types say it; the steward's way out is liberar-google."""
    return primary_type == "shopping_mall" or (
        not primary_type and "shopping_mall" in (types or ())
    )


def _google_not_atrativo(details: dict[str, Any]) -> bool:
    """Google says this is a business, not an atrativo: a non-place primaryType and no place
    type among ``types``. No primaryType (Google left it unset) → not judged here, except on
    hybrid details, which never carry one: judged on ``types`` like a Text Search result."""
    if _is_mall(details):
        return True
    if details.get("provider") == "hybrid":
        return _result_is_business(details)
    primary = details.get("primary_type") or ""
    business = _business_type(primary)
    return business and not _PLACE_TYPES.intersection(details.get("types") or ())


def _result_is_business(result: dict[str, Any]) -> bool:
    """_google_not_atrativo for a Text Search result, which carries ``types`` only (no
    primaryType): a business type among them and no place type. Not a mall: it never gives
    way (a mall card would take a nearby park's id), and Details then descarta it."""
    types = result.get("types") or ()
    business = any(_business_type(t) for t in types)
    return business and not _PLACE_TYPES.intersection(types)


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in km (pure math).

    Inlined (not imported from brave.domains.tripadvisor.ibge) to keep this
    brave.domains.places agent free of a cross-package import for ~8 lines of math.
    """
    r = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _best_match(
    results: list[dict[str, Any]],
    target_name: str,
    target_lat: float | None,
    target_lng: float | None,
    max_distance_km: float,
    category: Any = None,
    near_km: float = 0.0,
) -> dict[str, Any] | None:
    """Pick the Text Search result that confidently IS the target atrativo.

    Three guards, all of which a candidate must clear:
      - it must not be a geographic entity (``_GEOGRAPHIC_TYPE_MARKER`` in ``types``);
      - name token_set_ratio ≥ _NAME_MATCH_THRESHOLD;
      - when both target and candidate carry coordinates, within max_distance_km
        (rejects same-name places in other cities).

    The highest name score wins (first on a tie). On a card TA files as a place to visit
    (``category``, _ta_attraction_category) a BUSINESS winner (_result_is_business) gives way
    to the best non-business passer: "Piscinas Naturais de Pajuçara" is also the exact name of
    a tour agency, which outscored the tourist_attraction and got the card descartado. Only a
    business gives way — an exact-name premise (Usina de Xingó) keeps beating a place-typed
    "Mirante da Usina…" that token_set_ratio also scores 100 — and, with no target coords
    (locate), only to a passer in the business's own município (no distance guard there).
    Returns None when nothing passes → caller keeps the TA floor.

    The geographic guard runs FIRST and per-candidate (not as a post-hoc rejection of the
    winner) so a lower-scoring real POI in the same result set can still win — the
    município usually scores 100 on the name.
    """
    folded_target = _normalize_name(target_name)
    passers: list[tuple[float, dict[str, Any]]] = []
    have_target_coords = target_lat is not None and target_lng is not None
    for r in results:
        if _GEOGRAPHIC_TYPE_MARKER in (r.get("types") or []):
            continue  # município/bairro/sublocalidade — carries none of the fields we want
        name = r.get("name") or ""
        score = fuzz.token_set_ratio(folded_target, _normalize_name(name))
        loc = r.get("location") or {}
        rlat, rlng = loc.get("lat"), loc.get("lng")
        dist = (
            _haversine_km(target_lat, target_lng, rlat, rlng)
            if have_target_coords and rlat is not None and rlng is not None
            else None
        )
        near = near_km > 0 and dist is not None and dist <= near_km
        if score < (_NEAR_NAME_MATCH_THRESHOLD if near else _NAME_MATCH_THRESHOLD):
            continue
        # No target coords → no distance guard, and a name alone matched a church in Vitória
        # for one in Pirenópolis, and the river "Rio Preto" for "Cachoeira Saltos do Rio
        # Preto" (token_set_ratio scores a contained name 100). Then only a candidate whose
        # município resolved to an IBGE code qualifies ("" = name unresolved; the client
        # already dropped places Google puts in another UF, with or without coords here).
        if not have_target_coords and r.get("municipio_ibge") == "":
            continue
        if dist is not None and dist > max_distance_km:
            continue  # right name, wrong place (different city)
        passers.append((score, r))
    if not passers:
        return None
    best = max(passers, key=lambda p: p[0])[1]
    if _ta_attraction_category(category) and _result_is_business(best):
        places = [
            p for p in passers
            if not _result_is_business(p[1])
            and (have_target_coords or p[1].get("municipio_ibge") == best.get("municipio_ibge"))
        ]
        if places:
            best = max(places, key=lambda p: p[0])[1]
    return best


def _places_done(normalized: dict[str, Any], refresh: bool) -> bool:
    """run()'s Step 1: the PAID Places sub-step already ran (marker, or the cross-lane
    SignalAgent paid the Details: place_id_cache + weekday_text). ``refresh`` re-runs it."""
    return not refresh and bool(
        normalized.get("google_enriched")
        or (normalized.get("place_id_cache") and normalized.get("weekday_text"))
    )


def ta_unplaced(rio: RioRecord) -> bool:
    """TA's own geo puts the card in another UF than the stored one (``ta_uf`` != ``uf``)."""
    ta_uf = (rio.normalized or {}).get("ta_uf")
    return bool(ta_uf and rio.uf and ta_uf != rio.uf)


class PlacesEnrichmentAgent:
    """The single atrativo enrichment agent: description + distrito + hours/contact/price +
    review liveness, all off one Google Places ``place_details`` call.

    Leaves sub_state untouched and marks ``google_enriched`` instead — a finished Places-FSM
    record rests at "signals_gathered" with that marker. Serves both the TA inline path
    (sub_state None, dispatched by sweep_tripadvisor) and the Places-FSM discovery path
    (sub_state "signals_gathered"). Cross-lane guard: a record that already carries
    place_id_cache AND weekday_text was enriched by the Places-FSM SignalAgent — its PAID
    Places sub-step is skipped, but the description sub-step still runs (this agent is the
    ONLY writer of descricao_editorial, so that lane would otherwise never get one).

    Description: written by TourismCopywriter (Places context + web search, Norteia
    voice) when ``description_enabled`` and the record has no descricao_editorial yet. Gated
    separately from the Places call so an operator can disable the LLM/web-search spend while
    still getting hours/distrito/liveness. Distrito comes from Places addressComponents
    (distrito_hint → resolve_distrito), replacing the old MD-breadcrumb resolver.

    Args:
        places_client:      PlacesClientProtocol implementation (real/null/fake).
        session:            SQLAlchemy synchronous Session.
        config:             ScoreConfig with reliability weights (for the re-score).
        llm_client:         LLMClientProtocol for the copywriter. None → no description.
        distritos:          IBGE DTB distrito reference (resolve_distrito). None → distrito no-op.
        voice_model_slug:   Anthropic slug for the copywriter (a Sonnet slug).
        description_enabled: Gate the copywriter sub-step (description_enrichment_enabled).
        enable_web_search:   Offer the web_search tool to the copywriter (real sweeps only).
        search_client:      Parallel client → the copywriter runs in CASCADE mode (cascade_model,
                            mention + groundedness gates) instead of Sonnet + web_search.
                            atrativo_description_cascade_enabled. None → web_search mode.
        cascade_model:      Writer slug in cascade mode (atrativo_cascade_model).
        now:                Injectable reference clock (atualidade / recency). None → now.
        max_distance_km:    Text-Search match radius in km (places_match_max_distance_km).
    """

    def __init__(
        self,
        places_client: PlacesClientProtocol,
        session: Session,
        config: ScoreConfig,
        llm_client: LLMClientProtocol | None = None,
        distritos: list[IbgeDistrito] | None = None,
        voice_model_slug: str = DEFAULT_ANTHROPIC_MODEL,
        description_enabled: bool = True,
        enable_web_search: bool = True,
        now: datetime | None = None,
        max_distance_km: float = 20.0,
        search_client: Any = None,
        cascade_model: str = CASCADE_MODEL,
    ) -> None:
        self._places_client = places_client
        self._session = session
        self._config = config
        self._llm_client = llm_client
        self._distritos = distritos or []
        self._description_enabled = description_enabled
        self._now = now
        self._max_distance_km = max_distance_km
        self._copywriter = (
            TourismCopywriter(
                llm_client,
                model=cascade_model if search_client is not None else voice_model_slug,
                enable_web_search=enable_web_search,
                search_client=search_client,
            )
            if llm_client is not None
            else None
        )
        # locate()'s Text Search results when it fell back to a município consensus, keyed by
        # (nome, uf). The inline run() that follows re-matches them WITH the coords/seat
        # distance guard locate lacked (a result whose município name did not resolve can
        # still match near the seat; out-of-UF places never reach here — the client drops
        # them), instead of paying a second identical Text Search. One slot, in memory only —
        # Google content is never persisted beyond place_id (Places ToS).
        self._consensus_search: tuple[tuple[str, str], list[dict[str, Any]]] | None = None
        self.locate_failed = False  # set by locate(); see there

    async def locate(self, nome: str, uf: str, category: Any = None) -> dict[str, Any] | None:
        """Find WHERE an atrativo is when no other source could place it in a município.

        One Text Search, the same confident-match guards as run() (no coords to compare,
        so name + not-a-geographic-entity), and only results whose município resolved to
        an IBGE code of THIS UF (the client drops places Google puts in another UF and
        leaves ``municipio_ibge`` "" when the name did not resolve). Returns the matched
        result — place_id, location, municipio_ibge — or None. Never raises: a Places
        failure just means the card stays unmatched.

        A result whose addressComponents name no município is placed by its own coords
        (_place_by_coords). No confident match, but the in-UF results agree on ONE município
        (all of them, or a _CONSENSUS_SHARE majority of at least 2 that also holds the result
        whose name is closest to the card's) → returns
        only ``{"municipio_ibge", "consensus": True}``: the card is placed in the município
        the search clusters in, WITHOUT a place_id (none of the results is provably this
        atrativo, so run() keeps its own strict match). Measured on the 7 Chapada cards
        the name guard rejected: all 7 clustered correctly (e.g. "Jardim de Maytreia" vs
        "Mirante Jardim de Maytrea", score 83.7). No such majority → None.
        """
        self._consensus_search = None
        # Read by the TA ingest: a swallowed failure is "Places not consulted", so the
        # ibge_unmatched quarantine is not stamped as a final verdict (retried next sweep).
        self.locate_failed = False
        try:
            results = await self._places_client.text_search(nome, uf)
        except _PROPAGATE:
            raise
        except Exception:  # noqa: BLE001 — a Places defect never breaks the ingest
            logger.warning("places_locate_failed", uf=uf)
            self.locate_failed = True
            return None
        results = self._place_by_coords(results, uf)
        in_uf = [
            r
            for r in results
            if r.get("municipio_ibge") and _GEOGRAPHIC_TYPE_MARKER not in (r.get("types") or [])
        ]
        match = _best_match(in_uf, nome, None, None, self._max_distance_km, category)
        if match is not None:
            return match
        counts = Counter(r["municipio_ibge"] for r in in_uf).most_common(1)
        # A Google that does not know the atrativo answers with popular POIs of the capital
        # or the tourist hubs; a majority of THOSE is no evidence. The closest name must sit
        # in the winner too ("Praia de Pratagi" → "Praia da Sereia", Maceió).
        # ponytail: closest name ≠ right place; drop the majority path if it misplaces cards.
        folded = _normalize_name(nome)
        closest = max(
            in_uf,
            key=lambda r: fuzz.token_set_ratio(folded, _normalize_name(r.get("name") or "")),
            default=None,
        )
        if counts and (
            # all agree (a lone result included, as before) or a >= 2/3 majority of 2+
            counts[0][1] == len(in_uf)
            or (
                counts[0][1] >= 2
                and counts[0][1] >= _CONSENSUS_SHARE * len(in_uf)
                and closest is not None
                and closest["municipio_ibge"] == counts[0][0]
            )
        ):
            # Keyed on the ingest's normalize_name: run() reads the Rio's normalized name
            # (title-cased), locate() gets the raw TA card name ("Cachoeira do Abismo").
            # Not when the client batches: run() is deferred to the lot, after later
            # locate()s, and its pick is prefetched — the slot would reach the wrong run().
            if not self.prefetches:
                self._consensus_search = ((normalize_name(nome), uf), results)
            return {"municipio_ibge": counts[0][0], "consensus": True}
        return None

    def _place_by_coords(self, results: list[dict[str, Any]], uf: str) -> list[dict[str, Any]]:
        """Give a result with coords whose município did not resolve the nearest seat of
        ``uf`` (within _COORDS_SEAT_RADIUS_KM). Copies; the input dicts are untouched.

        Only when Google put the result in ``uf`` (``uf_short``): the client keeps a result
        with no state component (fail open), which near a border may be in the next state.
        A município read from ``locality`` (no level_2) must also sit within the radius of
        its own seat: a distrito named like another município resolves to that one's code.
        ponytail: nearest seat, not a polygon — a point near a border of a big município can
        land on the neighbour's seat; IBGE polygons would fix it if that shows up.
        """

        def coords(r: dict[str, Any]) -> tuple[Any, Any]:
            loc = r.get("location") or {}
            return loc.get("lat"), loc.get("lng")

        todo = [
            r for r in results
            if None not in coords(r)
            and (r.get("municipio_ibge") == "" or r.get("municipio_from_locality"))
        ]
        if not todo:
            return results
        seats = {
            m.ibge_code: m
            for m in self._session.scalars(select(Municipio).where(Municipio.uf == uf)).all()
            if isinstance(m, Municipio)
        }
        out = []
        for r in results:
            if any(r is t for t in todo) and seats:
                lat, lng = coords(r)
                own = seats.get(r.get("municipio_ibge") or "")
                if own is None or _haversine_km(lat, lng, own.lat, own.lng) > _COORDS_SEAT_RADIUS_KM:
                    dist, seat = min(
                        ((_haversine_km(lat, lng, m.lat, m.lng), m) for m in seats.values()),
                        key=lambda pair: pair[0],
                    )
                    near = dist <= _COORDS_SEAT_RADIUS_KM and r.get("uf_short") == uf.upper()
                    r = {**r, "municipio_ibge": seat.ibge_code if near else ""}
            out.append(r)
        return out

    @property
    def prefetches(self) -> bool:
        """The client batches lookups (the hybrid: an Apify run costs ~60 s FIXED, so a page
        or lot goes in one run). Class-level check: a MagicMock client never qualifies."""
        client = self._places_client
        return not isinstance(client, NullPlacesClient) and inspect.iscoroutinefunction(
            getattr(type(client), "prefetch", None)
        )

    def _reference(
        self, lat: float | None, lng: float | None, municipio_ibge: str | None
    ) -> tuple[float | None, float | None, float]:
        """(lat, lng, radius) a lookup — and the hybrid's pick — measures from: the record's
        own point at max_distance_km, else its município seat at _SEAT_RADIUS_KM — otherwise
        a same-name place anywhere in the UF wins (Luziânia's Igreja N. S. do Rosário took
        the one in Flores de Goiás, ~190 km away). (None, None, …) when neither."""
        if lat is not None and lng is not None:
            return lat, lng, self._max_distance_km
        seat = self._session.get(Municipio, municipio_ibge) if municipio_ibge else None
        if isinstance(seat, Municipio):
            return seat.lat, seat.lng, max(self._max_distance_km, _SEAT_RADIUS_KM)
        return None, None, self._max_distance_km

    def _prefetch_item(self, rio: RioRecord, refresh: bool) -> dict[str, Any] | None:
        """The lookup run() will make for ``rio`` (same skips, same reference), or None."""
        normalized = rio.normalized or {}
        if ta_unplaced(rio) or _places_done(normalized, refresh):
            return None
        include_reviews = float(normalized.get("atualidade_value") or 0.0) < 100.0
        if normalized.get("place_id_cache"):
            return {"place_id": normalized["place_id_cache"], "include_reviews": include_reviews}
        if not normalized.get("name"):
            return None
        ref_lat, ref_lng, radius = self._reference(
            normalized.get("lat"), normalized.get("lon"), normalized.get("municipio_id")
        )
        if ref_lat is None:
            return None  # run() will not search it either
        return {
            "nome": normalized["name"],
            "municipio": normalized.get("municipio") or "",
            "uf": rio.uf or normalized.get("uf") or "",
            "lat": ref_lat,
            "lng": ref_lng,
            "radius_km": radius,
            "include_reviews": include_reviews,
        }

    def prefetch_items(self, rios: Any, *, refresh: bool = False) -> list[dict[str, Any]]:
        """The lookups run() will make for ``rios`` (same skips, same reference). Reads the
        session (município seats): call it BEFORE closing the transaction the batched run
        must not hold."""
        if not self.prefetches:
            return []
        return [i for i in (self._prefetch_item(r, refresh) for r in rios) if i is not None]

    async def prefetch(self, items: list[dict[str, Any]]) -> None:
        """One batched lookup for ``items``. Never raises but _PROPAGATE: after a failed
        prefetch run() keeps each record's TA floor (ApifyBatchFailedError) and a later lot
        retries it."""
        if not items:
            return
        try:
            await self._places_client.prefetch(items)  # type: ignore[attr-defined]
        except _PROPAGATE:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("places_prefetch_failed", items=len(items), error=type(exc).__name__)

    def wants_description(self, rio: RioRecord, normalized: dict[str, Any] | None = None) -> bool:
        """The description sub-step's gate. Reads ``rio`` only — no I/O, no writes.

        ``normalized`` is the record as the current pass left it (Google's types just
        fetched); default ``rio.normalized``.
        """
        if normalized is None:
            normalized = rio.normalized or {}
        return bool(
            self._description_enabled
            and self._copywriter is not None
            and not ta_unplaced(rio)
            and not normalized.get("descricao_editorial")
            and bool(normalized.get("name"))
            and rio.routing != "descarte"
            # A verdict a steward must give first (a business match, closed for good on a
            # place that cannot close, a category no one calls a place): a description
            # verdict would overwrite the reason (and a re-score drop it) — see
            # description_candidates_filter.
            and rio.dlq_reason not in STEWARD_REVIEW_REASONS
            and not categoria_nao_confirmada(rio.canonical_key or "", normalized)
            and int(normalized.get("descricao_attempts") or 0) < _MAX_DESCRIPTION_ATTEMPTS
            # A live batch already holds a PAID request for this record's description.
            # Turning atrativo_description_batch_enabled OFF (the operator action that flag
            # exists to support) re-enables THIS inline copywriter within one sweep, and
            # nothing else here can see the in-flight request: descricao_editorial is still
            # absent and descricao_attempts is still 0. Without this guard the flip bills a
            # second full-price Sonnet+web_search call for prose Anthropic is already
            # producing, and collect overwrites the inline one an hour later. The stamp is
            # cleared in the same transaction as the batched writes, so it un-blocks itself.
            and not rio.descricao_batch_id
        )

    async def write_description(
        self, nome: str, municipio: str, uf: str, details: dict[str, Any], local: str = ""
    ) -> tuple[str | None, CascadeResult | None, bool]:
        """The copywriter's network I/O: (prose, cascade, no_spend). Never touches the Session.

        Split out of run() so brave.describe_uf can gather it for a whole chunk and hand
        each result back through ``run(rio, description=...)``.
        """
        assert self._copywriter is not None
        try:
            if self._copywriter.cascade:
                cascade = await self._copywriter.write_cascade(
                    nome, municipio, uf, places_context=details, local=local
                )
                return cascade.prose, cascade, False
            prose = await self._copywriter.write(nome, municipio, uf, places_context=details)
            return prose, None, False
        except ProviderBalanceError:
            # Must propagate — a balance wall halts the caller; it is not read as
            # "no attempt, keep going" like the CostGuardError no-spend tuple below.
            raise
        except CostGuardError:
            # The daily budget tripped BEFORE dispatch: no token spent, so no attempt
            # happened. Burning the budget here would let one budget trip per sweep
            # exclude the WHOLE backlog from descriptions after 3 sweeps.
            return None, None, True

    async def run(
        self,
        rio: RioRecord,
        description: tuple[str | None, CascadeResult | None, bool] | None = None,
        *,
        refresh: bool = False,
    ) -> None:
        """Enrich one atrativo with Google Places signals (hours + review liveness).

        ``description`` is an already-fetched write_description() result; None → fetch here.
        ``refresh`` re-runs the PAID sub-step on an already-enriched record (brave.refresh_places):
        with place_id_cache set that is one Place Details call, never a Text Search.

        Runs for a TA atrativo REGARDLESS of routing — a dlq'd record (TA scores
        ~55 < 80 and only reaches Mar via steward validation) still gets Google hours,
        coords, and google_place_id, all valuable the moment a steward validates it to
        Mar. Idempotency is keyed on the ``google_enriched`` normalized marker, NOT
        sub_state (the description step dlq-bounces sub_state to None, so a sub_state
        gate would never fire). This step does NOT participate in the sub_state FSM.
        ``google_enriched`` means "the PAID Places sub-step has run for this record" —
        NOT "everything is done": the description sub-step is re-attempted on later
        passes while descricao_editorial is missing, for at most
        _MAX_DESCRIPTION_ATTEMPTS tries (``descricao_attempts``).

        Pipeline:
          1. Skip the PAID Places sub-step when already done (marker / cross-lane);
             return only when there is also no description left to backfill.
          2. Resolve place_id: use place_id_cache if present, else Text Search + match.
          3. place_details → business_status CLOSED_* (confident match) → descarte, or DLQ
             for a steward when the card is a natural place or the match a business.
          4. weekday_text (hours) + Google coords + atualidade=max(TA,Google) +
             most_recent_review_at + place_id_cache/google_place_id.
          5. Mark google_enriched, flag_modified, município × address check (TA cards:
             move or flag, apply_address_municipio), re-score (route_by_score).
        """
        if ta_unplaced(rio):
            # TA put the card in another UF and nothing placed it there: a Text Search /
            # description in the stored UF can only find a homonym, and a cascade pass would
            # re-decide (drop) the TA municipio_nao_confirmado verdict. The backfill re-places it.
            logger.info("places_enrich_skipped_ta_unplaced", rio_id=str(rio.id), uf=rio.uf)
            return
        # Step 1: the PAID Places sub-step is one-shot — either this agent already ran
        # (google_enriched marker) or the Places-FSM SignalAgent already spent the
        # Details SKU (cross-lane: place_id_cache + weekday_text). The DESCRIPTION
        # sub-step is NOT one-shot: a record whose copywriter pass failed or was
        # disabled is backfilled on a later pass at ZERO Places spend (details stays
        # empty → the copywriter grounds on web_search alone). wants_description
        # mirrors the description sub-step's own condition below.
        normalized = rio.normalized or {}
        places_done = _places_done(normalized, refresh)
        attempts = int(normalized.get("descricao_attempts") or 0)
        wants_description = self.wants_description(rio)
        # Exhausted budget is SILENT otherwise (the record just stops getting descriptions,
        # forever, until an operator clears the counter in JSONB). Log it on every pass so
        # "descriptions stopped" is diagnosable from the logs alone.
        if (
            self._description_enabled
            and self._copywriter is not None
            and not normalized.get("descricao_editorial")
            and attempts >= _MAX_DESCRIPTION_ATTEMPTS
        ):
            logger.warning(
                "description_attempts_exhausted",
                rio_id=str(rio.id),
                uf=rio.uf,
                attempts=attempts,
                max_attempts=_MAX_DESCRIPTION_ATTEMPTS,
            )
        if places_done and not wants_description:
            if not normalized.get("google_enriched"):
                # Cross-lane: the SignalAgent already paid the Details SKU. Without the marker
                # the stalled-chain sweeper re-selects this record every pass (google_enriched
                # NULL) and describe_uf never sees it.
                persist_normalized(
                    self._session, rio, normalized, {**normalized, "google_enriched": True}
                )
                self._session.flush()
            return

        nome: str = normalized.get("name") or ""
        uf: str = rio.uf or normalized.get("uf") or ""
        municipio: str = normalized.get("municipio") or ""
        municipio_ibge: str = normalized.get("municipio_id") or ""
        lat = normalized.get("lat")
        lng = normalized.get("lon")  # routing.normalize stores longitude under "lon"

        new_normalized = dict(normalized)
        hours_written = False
        ref_date = self._now or datetime.now(UTC)

        # Step 2+3: resolve place_id, fetch details. Skipped entirely once places_done —
        # a description-only backfill pass spends NO Places SKU. ANY external failure
        # degrades to the TA floor — a Places defect can never strand the record.
        details: dict[str, Any] = {}
        target: Municipio | None = None  # where the address moves it (judge_address_municipio)
        place_id: str = normalized.get("place_id_cache") or ""
        consensus, self._consensus_search = self._consensus_search, None
        # Reviews are the only field that lifts Place Details from Enterprise ($20/1k) to
        # Enterprise+Atmosphere ($25/1k). Operator rule (10/2026): a TA review under 60 days
        # (atualidade already 100) is the recency signal and Google's reviews are skipped;
        # without one, Google's reviews are fetched for it. Corroboração never depends on
        # which source answered (it counts TA reviews only).
        # ponytail: a skipped Google date is not fetched again here; a record promoted >90 days
        # after its TA review then leans on the backstop's established-place window.
        include_reviews = float(normalized.get("atualidade_value") or 0.0) < 100.0
        # True only once Places really answered for this record: a conclusive no-match or a
        # non-empty Details. Gates the google_enriched marker (Step 5).
        places_consulted = False
        offline = isinstance(self._places_client, NullPlacesClient)
        if not places_done and not offline:
            try:
                details_usd = (
                    USD_DETAILS_ENTERPRISE_ATMOSPHERE if include_reviews else USD_DETAILS_ENTERPRISE
                )
                check_budget = getattr(self._places_client, "check_budget", None)
                if check_budget is not None and not place_id and nome and consensus is None:
                    # Budget for the PAIR before paying the first: a cap that trips on the
                    # Details would leave a Text Search paid for nothing (paid again on resume).
                    check_budget(USD_TEXT_SEARCH_PRO + details_usd)
                if not place_id and nome:
                    ref_lat, ref_lng, radius = self._reference(lat, lng, municipio_ibge)
                    search = getattr(self._places_client, "search", None)
                    near_km = 0.0
                    if consensus is not None and consensus[0] == (normalize_name(nome), uf):
                        results = consensus[1]
                    elif search is not None:
                        # Hybrid: Google picks the place around the reference and Apify names
                        # it; the _best_match below is the validation. No match is
                        # conclusive — never a fallback to the Text Search Pro.
                        if ref_lat is None:
                            # Nothing to pick around (no point, no seat): no answer — no
                            # marker, retried later.
                            raise LookupError("hybrid: no reference point")
                        results = await search(
                            nome, municipio, uf, lat=ref_lat, lng=ref_lng, radius_km=radius,
                            include_reviews=include_reviews,
                        )
                        if lat is not None and lng is not None:  # its own point, not a seat
                            near_km = _NEAR_KM
                    else:
                        results = await self._places_client.text_search(nome, uf)
                    match = _best_match(
                        results, nome, ref_lat, ref_lng, radius, normalized.get("category"),
                        near_km=near_km,
                    )
                    if match is not None:
                        place_id = match.get("place_id") or ""
                if place_id:
                    # Stamped on the attempt, not the success: a place Google no longer
                    # serves must not be re-billed by every daily refresh.
                    new_normalized["places_refreshed_at"] = ref_date.isoformat()
                    details = await self._places_client.place_details(
                        place_id, include_reviews=include_reviews
                    )
                    places_consulted = bool(details)
                    if not include_reviews:
                        logger.info("places_details_reviews_skipped", rio_id=str(rio.id), uf=uf)
                else:
                    # No confident match (or no name to search): a conclusive answer — paying
                    # the Text Search again would return the same thing.
                    places_consulted = True
            except _PROPAGATE:
                raise
            except Exception as exc:  # noqa: BLE001 — Places failure keeps the TA floor
                if refresh and isinstance(exc, ApifyBatchFailedError):
                    # Nothing was asked for this record: raise so refresh_places rolls it
                    # back unstamped (still due) instead of skipping it for 60-90 days.
                    raise
                logger.warning("places_enrich_failed_kept_floor", rio_id=str(rio.id))
                details = {}
                if isinstance(exc, ApifyNoResultError):
                    # Apify answered and cannot open this id's listing: conclusive, like a
                    # Google no-match — else every backfill pass re-pays it, forever.
                    places_consulted = True
                if "NotFound" in type(exc).__name__ and normalized.get("place_id_cache"):
                    # Google retired the cached id: clear it (persist_normalized merges, so
                    # None, not pop) so the next pass re-resolves by Text Search instead of
                    # failing on the dead id forever.
                    new_normalized["place_id_cache"] = None
                    new_normalized["google_place_id"] = None
                elif place_id and not normalized.get("place_id_cache") and (
                    "NotFound" not in type(exc).__name__
                ):
                    # The (paid) Text Search matched but Details failed transiently: keep the
                    # id so the next pass goes straight to Details instead of re-searching.
                    new_normalized["place_id_cache"] = place_id

        if details:
            business_status: str = details.get("business_status", "UNKNOWN")
            new_normalized["google_primary_type"] = details.get("primary_type") or None
            new_normalized["google_types"] = list(details.get("types") or [])

            # Step 3: CLOSED_* or a business (not a place) on a confident match → hard
            # descarte (mirror SignalAgent), or DLQ for a steward (see below). A record already in Mar leaves it and the publish
            # outbox retracts it from the API (F47).
            closed = business_status in CLOSED_STATUSES
            # A steward accepted THIS id as the place (never a mall: operator rule).
            accepted = (
                bool(place_id)
                and normalized.get(GOOGLE_TIPO_ACEITO_KEY) == place_id
                and not _is_mall(details)
            )
            business = _google_not_atrativo(details) and not _drinks_tourism(
                normalized.get("category"), details
            )
            if closed or (business and not accepted):
                # A business match on a card TA files as a place to visit (Praias, Museus…)
                # is likely a same-name business: a steward decides (DLQ), no descarte. None
                # of its data is written. Malls stay out regardless (operator rule). Closed:
                # the same for a business match, and for a natural place, which never closes.
                # A market TA files under "Lojas" (Mercado Público, Casa do Artesão) is a store
                # to Google, never a place type, and hybrid types can call it a mall (Mercado
                # Público de Florianópolis): a steward decides, no descarte.
                category = normalized.get("category")
                mall = _is_mall(details)
                if closed:
                    review = not mall and (
                        _ta_nature_category(category)
                        or (_ta_attraction_category(category) and _google_not_atrativo(details))
                    )
                    reason = GOOGLE_FECHADO_REVISAO_REASON if review else "closed_place"
                else:
                    review = is_market_name(normalized.get("name")) or (
                        not mall and _ta_attraction_category(category)
                    )
                    reason = GOOGLE_TIPO_NEGOCIO_REASON if review else "nao_atrativo"
                new_normalized["google_enriched"] = True
                if review:
                    # The business's id (a locate() match rides in as place_id_cache) must not
                    # stay: refresh_places would re-bill and re-review it, and a steward's Mar
                    # approval would publish the business's id. None: persist_normalized merges.
                    new_normalized["place_id_cache"] = None
                    new_normalized["google_place_id"] = None
                persist_normalized(self._session, rio, normalized, new_normalized)
                routing_before = rio.routing
                rio.routing = "dlq" if review else "descarte"
                rio.dlq_reason = reason
                cause = {
                    "reason": reason,
                    "business_status": business_status,
                    "primary_type": details.get("primary_type") or None,
                    "place_id": place_id,
                    "place_name": details.get("name") or None,
                    "place_address": details.get("formatted_address") or None,
                }
                # What the Log says Google filed it as: hybrid details have no primaryType.
                kind = cause["primary_type"] or next(
                    (t for t in details.get("types") or () if t == "shopping_mall"
                     or _business_type(t)),
                    None,
                )
                write_audit(
                    session=self._session,
                    action="places_hard_descarte",
                    entity_type="attraction",
                    record_id=rio.id if isinstance(rio.id, uuid.UUID) else None,
                    before_state={"routing": routing_before},
                    # types: aceitar-place judges THIS match (mall?) on them; the record's
                    # google_types belong to whatever Details call ran last.
                    after_state={"routing": rio.routing, **cause,
                                 "types": list(details.get("types") or [])},
                    actor="places_enrichment_agent",
                )
                # The atrativo's Log tab must say WHY it left the pipeline — the audit row
                # alone is invisible there. Public business data only (Places listing).
                canonical_key = rio.canonical_key or ""
                record_event(
                    session=self._session,
                    source=canonical_key.split(":", 1)[0] if canonical_key else "unknown",
                    source_ref=canonical_key,
                    stage="places_review" if review else "places_descarte",
                    status="skip" if review else "fail",
                    message=(
                        (
                            f"Google Places marca como {_CLOSED_LABELS.get(business_status, business_status)}"
                            + (f", mas o TripAdvisor diz {category} — revisão humana" if review else "")
                            if closed
                            else f"Google Places classifica como {kind}, mas o "
                            f"TripAdvisor diz {normalized.get('category')} — revisão humana"
                            if review
                            else f"Google Places classifica como {kind}, não é atrativo"
                        )
                        + (f" ({cause['place_name']})" if cause["place_name"] else "")
                    ),
                    entity_type="attraction",
                    uf=rio.uf,
                    rio_id=rio.id if isinstance(rio.id, uuid.UUID) else None,
                    data={**cause, "routing_before": routing_before},
                )
                self._session.flush()
                logger.info(
                    "places_enrich_dlq_review" if review else "places_enrich_hard_descarte",
                    rio_id=str(rio.id),
                    reason=reason,
                )
                return

            # Step 4: opening hours + liveness boost (never lowers the score).
            weekday_text: list[str] = details.get("weekday_text", [])
            reviews: list[dict[str, Any]] = details.get("reviews", [])

            if weekday_text:
                new_normalized["weekday_text"] = weekday_text
                hours_written = True

            # Adopt Google's precise coordinates (more accurate than TA's). normalize
            # stores longitude under "lon"; these flow to canonical → norteia-api push.
            gloc = details.get("location") or {}
            g_lat, g_lng = gloc.get("lat"), gloc.get("lng")
            if g_lat is not None and g_lng is not None:
                new_normalized["lat"] = g_lat
                new_normalized["lon"] = g_lng

            google_atualidade = _compute_atualidade(reviews, ref_date)
            existing_atualidade = float(new_normalized.get("atualidade_value", 0.0))
            new_normalized["atualidade_value"] = max(existing_atualidade, google_atualidade)

            # most_recent_review_at = the later of (existing TA date, newest Google date) —
            # the same merge as SignalAgent. Reviews skipped → no Google date → the existing
            # one stands (atualidade too: the skip requires it already at 100).
            new_normalized.update(_merged_recency(new_normalized, reviews))

            # place_id_cache: internal FSM lookup key (refresh finds by id, not text).
            # google_place_id: the same id exposed as a clean platform-facing canonical
            # field → flows to norteia-api (both lanes write it — see routing.normalize).
            new_normalized["place_id_cache"] = place_id
            new_normalized["google_place_id"] = place_id
            new_normalized["google_fetched_at"] = ref_date.isoformat()
            # Google's pt-BR name for the place (Details asks language pt-BR): TA leaks an
            # English name when its location has none in Portuguese ("Juscelino Kubitschek
            # Bridge"). Kept apart; the Mar snapshot picks the display name (display_name).
            if details.get("name"):
                new_normalized["google_name"] = details["name"]

            # Structured operational fields (discrete keys, NEVER in the description prose).
            phone = details.get("international_phone_number")
            website = details.get("website")
            price_level = details.get("price_level")
            address = details.get("formatted_address")
            if phone:
                new_normalized["phone"] = phone
            if website:
                new_normalized["website"] = website
            if price_level:
                new_normalized["price_level"] = price_level
            if address:
                new_normalized["address"] = address

            # Places-FSM parity: build_push_payload reads business_status and
            # reviews_recent_count off normalized["signal"] (the SignalResult block the
            # SignalAgent writes) — without it the TA lane pushes both as null.
            # No reviews fetched ≠ zero recent reviews: keep the last known count, or leave
            # it unknown (the push sends null) rather than claim 0.
            # Hybrid: Apify scrapes apify_max_reviews (1, newest) per place — a count of that
            # sample would cap the field at 1, so it is not a count either.
            reviews_recent_count = (
                sum(1 for r in reviews if _is_recent_review(r, ref_date))
                if include_reviews and details.get("provider") != "hybrid"
                else (normalized.get("signal") or {}).get("reviews_recent_count")
            )
            new_normalized["signal"] = SignalResult(
                business_status=business_status,
                weekday_text=weekday_text,
                atualidade_value=new_normalized["atualidade_value"],
                reviews_recent_count=reviews_recent_count,
            ).model_dump()

            # The address may put the atrativo in another município than TA's grouping: the
            # distrito and the description below belong to where it will be (moved at Step 5).
            _, target = judge_address_municipio(self._session, rio, details)
            if target is not None:
                municipio, municipio_ibge = target.nome, target.ibge_code

            # Distrito from Places addressComponents (admin_area_level_3 → resolve_distrito),
            # replacing the old MD-breadcrumb resolver. Same six canonical keys the discovery
            # lane writes; all None when there's no hint / no reference table / no match.
            distrito_hint = details.get("distrito_hint")
            match = (
                resolve_distrito(distrito_hint, municipio_ibge, self._distritos)
                if (self._distritos and distrito_hint and municipio_ibge)
                else None
            )
            if match is not None:
                new_normalized["distrito_name"] = match.nome
                new_normalized["distrito_code"] = match.distrito_code
                new_normalized["distrito_municipio_ibge"] = match.ibge_code
                new_normalized["subdistrito_name"] = None
                new_normalized["subdistrito_code"] = None
                new_normalized["distrito_source"] = "places_admin_area_level_3"
        else:
            logger.info("places_enrich_kept_floor", rio_id=str(rio.id), uf=uf)

        # The category gate, on what this pass learned: a TA card that neither its TA category
        # nor Google's types call a place to visit waits for a steward (categoria_revisao, set
        # after the re-score below) and gets no description. Only once Google answered (now or
        # on an earlier pass): a Places failure judges nothing. Mar rows are left alone.
        google_answered = places_consulted or bool(normalized.get("google_enriched"))
        held = (
            google_answered
            and rio.routing not in ("mar", "descarte")
            and categoria_nao_confirmada(rio.canonical_key or "", new_normalized)
        )
        wants_description = self.wants_description(rio, new_normalized)

        # Description (TourismCopywriter): grounded in the Places context + web search, in the
        # Norteia voice. Gated by description_enabled; skipped if a description already exists
        # (idempotent refresh). Runs even without a Places match — web_search can still ground
        # it from name+município+UF. Never raises (copywriter returns None on any failure).
        description_written = bool(new_normalized.get("descricao_editorial"))
        # Same predicate as the Step-1 gate (routing + attempt budget included) — the two
        # conditions MUST agree, so this branch reuses it instead of restating it.
        cascade: CascadeResult | None = None
        judged = False  # see below: the cascade reached a verdict on the description
        if wants_description and self._copywriter is not None:
            if description is None:
                hint = new_normalized
                if target is not None:  # TA's município and its distrito must not name the search
                    hint = {**new_normalized, "municipio": municipio}
                    if hint.get("distrito_municipio_ibge") != target.ibge_code:
                        hint["distrito_name"] = None
                description = await self.write_description(
                    nome, municipio, uf, details, local_hint(hint)
                )
            prose, cascade, no_spend = description
            if no_spend:
                logger.warning(
                    "copywriter_cost_guard_no_attempt", rio_id=str(rio.id), attempts=attempts
                )
            if cascade is not None and cascade.busca is not None:
                # Every paid search is kept whole, whatever the verdict — descriptions
                # get regenerated later with another model from these rows (§29).
                b = cascade.busca
                self._session.add(
                    AtrativoBusca(
                        canonical_key=rio.canonical_key or "",
                        nome=nome,
                        municipio=municipio or None,
                        uf=uf or None,
                        provider="parallel",
                        mode=b.mode,
                        objective=b.objective,
                        queries=b.queries,
                        search_id=b.search_id,
                        results=b.results,
                        usage=b.usage,
                        warnings=b.warnings,
                        usd_cost=b.usd,
                        latency_ms=b.latency_ms,
                    )
                )
            if prose:
                new_normalized["descricao_editorial"] = prose
                new_normalized["completude_value"] = max(
                    float(new_normalized.get("completude_value", 0.0)),
                    _COMPLETUDE_WITH_DESCRIPTION,
                )
                description_written = True
            elif cascade is not None and cascade.rate_limited:
                # A 429 that outlived the retries says nothing about the atrativo: keep the
                # budget so the next pass tries again (19/10: 73 records lost one this way).
                logger.warning(
                    "copywriter_rate_limited_no_attempt", rio_id=str(rio.id), attempts=attempts
                )
            elif not no_spend:
                # Only a real invocation that produced no prose burns budget; success, a
                # pre-dispatch cost-guard block and a 429 never increment. After
                # _MAX_DESCRIPTION_ATTEMPTS the record stops re-entering the pass (see the
                # constant for why this is a count, not a flag).
                new_normalized["descricao_attempts"] = attempts + 1
            # A pass that reached a verdict on the description. A transient failure (search or
            # writer error: no prose, no motivo) judged nothing: it must neither release a
            # sticky description verdict nor wipe the steward's draft from an earlier pass.
            # Nor does sem_mencao over an earlier written verdict: this search missed the
            # atrativo and the model never wrote, which says nothing about that draft or
            # município verdict (an earlier search did reach the place).
            judged = cascade is not None and (
                cascade.prose is not None or cascade.motivo is not None
            ) and not (
                cascade.motivo == "sem_mencao"
                and normalized.get("descricao_gate")
                in ("nao_fundamentada", "municipio_nao_confirmado")
            )
            if judged:
                # Gate verdicts are board-only (excluded from the Mar canonical). A gated pass
                # burns an attempt like any spend without prose — the search was paid — so a
                # record the index does not cover stops re-searching after
                # _MAX_DESCRIPTION_ATTEMPTS, and a later pass can still succeed if coverage
                # improves. Success clears a stale verdict from an earlier attempt.
                new_normalized["descricao_gate"] = cascade.motivo
                new_normalized["descricao_rascunho"] = cascade.rascunho
                new_normalized["descricao_groundedness"] = cascade.groundedness

        # Step 5: mark enriched (idempotency), mutate normalized, re-score. sub_state is
        # left untouched — a dlq record stays in the plain DLQ (sub_state=None) queue.
        # Marked only when Places really answered (or already had): a failure / offline
        # client leaves it unset so the paid sub-step is retried on a later pass.
        if places_done or places_consulted:
            new_normalized["google_enriched"] = True
        # Merge, never overwrite — see persist_normalized. From here on the merged value is
        # what the audit row, the timeline event and the re-score must read.
        new_normalized = persist_normalized(self._session, rio, normalized, new_normalized)
        if details:
            apply_address_municipio(self._session, self._config, rio, details)
            new_normalized = dict(rio.normalized or {})

        write_audit(
            session=self._session,
            action="places_enriched",
            entity_type="attraction",
            record_id=rio.id if isinstance(rio.id, uuid.UUID) else None,
            before_state={"routing": rio.routing},
            after_state={
                "weekday_text_set": hours_written,
                "descricao_editorial_set": description_written,
                "atualidade_value": new_normalized.get("atualidade_value"),
                "completude_value": new_normalized.get("completude_value"),
            },
            actor="places_enrichment_agent",
        )
        self._session.flush()

        # Re-score: atualidade/completude may have changed → borderline record can move mar↔dlq.
        # Verdicts stay sticky (C5) unless THIS pass re-judged them — fresh Details re-decide
        # temporarily-closed, a cascade run re-decides the description verdicts (re-applied
        # below when they still hold). A description-only pass (no Details) used to erase
        # closed_temporarily and could carry the record to Mar.
        redecided: set[str] = set()
        if details:
            redecided.add(TEMPORARILY_CLOSED_REASON)
        if judged:
            redecided |= {"descricao_nao_fundamentada", "municipio_nao_confirmado"}
        if google_answered:
            redecided.add(CATEGORIA_REVISAO_REASON)  # re-applied below while it still holds
        route_by_score(self._session, rio, self._config, redecided=redecided)
        # Ungrounded prose goes to the human queue, not to Mar: the draft sits in
        # descricao_rascunho for a steward, and the reason overrides the score one so the DLQ
        # says what to look at. The invariant does not depend on this routing — the draft is
        # never written to descricao_editorial, so no re-score can carry it to Mar.
        if cascade is not None and cascade.motivo == "nao_fundamentada":
            rio.routing = "dlq"
            rio.dlq_reason = "descricao_nao_fundamentada"
        # The search never names the record's município: a steward must fix the record (a
        # Nascente homonym geocode), not the description — so it leaves Mar's path too.
        if cascade is not None and cascade.motivo == "municipio_nao_confirmado":
            rio.routing = "dlq"
            rio.dlq_reason = "municipio_nao_confirmado"
        # Over the score, recency and description verdicts (the category is judged first:
        # no description is written while it holds), never over a human's or Google's.
        if held and (
            rio.dlq_reason not in STICKY_DLQ_REASONS
            or rio.dlq_reason in _CATEGORIA_OVERRIDES
        ):
            rio.routing = "dlq"
            rio.dlq_reason = CATEGORIA_REVISAO_REASON
        # Temporarily closed (Places, confident match): enriched like any other record, but
        # never promoted — a steward decides. Wins over the other DLQ reasons: it is the one
        # the steward must see first (the Painel badges it "Fechado Temporariamente").
        temporarily_closed = details.get("business_status") == TEMPORARILY_CLOSED
        if temporarily_closed:
            rio.routing = "dlq"
            rio.dlq_reason = TEMPORARILY_CLOSED_REASON
        self._session.flush()
        # One atrativo per place: a TA twin card (or a tour named after the place) that
        # Places matched to a place_id another atrativo of the município holds is discarded.
        resolve_place_twins(self._session, rio, actor="places_enrichment_agent")

        # Append-only Log-tab timeline event (keyed by canonical_key — the drawer key).
        # LGPD: public-geo / engineering fields only — never review text.
        canonical_key = rio.canonical_key or ""
        record_event(
            session=self._session,
            source=canonical_key.split(":", 1)[0] if canonical_key else "unknown",
            source_ref=canonical_key,
            stage="places_enriched",
            status="ok" if (hours_written or description_written) else "skip",
            message=(
                "Google Places marca como fechado temporariamente — mantido no DLQ"
                if temporarily_closed
                else f"Categoria {normalized.get('category') or 'ausente'} não é de atrativo e o "
                "Google não confirma um lugar — revisão humana"
                if rio.dlq_reason == CATEGORIA_REVISAO_REASON
                else None
            ),
            entity_type="attraction",
            uf=rio.uf,
            rio_id=rio.id if isinstance(rio.id, uuid.UUID) else None,
            data={
                "business_status": details.get("business_status"),
                "hours_written": hours_written,
                "description_written": description_written,
                "descricao_gate": cascade.motivo if cascade is not None else None,
                "atualidade_value": new_normalized.get("atualidade_value"),
                "routing": rio.routing,
            },
        )
        self._session.flush()

        logger.info(
            "places_enriched",
            rio_id=str(rio.id),
            routing=rio.routing,
            hours_written=hours_written,
            description_written=description_written,
        )
