"""Pydantic-settings configuration hierarchy for norteia-brave.

Three root config classes (D-10, D-12):
  - ScoreConfig        — reliability weights and thresholds (env_prefix BRAVE_SCORE_)
  - LLMConfig          — LLM provider slugs and budget (env_prefix BRAVE_LLM_)
  - DBConfig           — database and Redis URLs (env_prefix BRAVE_DB_)
  - WhatsAppConfig     — WhatsApp BSP (Twilio) config (env_prefix BRAVE_WA_)
  - RampConfig         — volume ramp limits (env_prefix BRAVE_WA_RAMP_)
  - TripAdvisorConfig  — TripAdvisor scraper config (env_prefix BRAVE_TA_)

Plus a composite AppConfig that aggregates all six.

CR-02: No Field(alias=...) on any field in any config class.
  Aliases let a bare env var shadow the prefixed key (secret-shadowing).
  All fields resolve ONLY from their exact prefixed env var name.
"""

from typing import Literal

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class ScoreConfig(BaseSettings):
    """Reliability scoring weights and the single Mar routing threshold.

    All weight fields default to the reliability calibration values.
    Routing is binary: score >= threshold_mar → "mar", else → "dlq"
    (no descarte band). threshold_mar is a tunable knob — treat as a starting
    point and calibrate on the first state before national fan-out
    (see D-14, PITFALLS §1).
    """

    # Weights (must sum to 100)
    weight_origem: float = 30.0
    weight_completude: float = 20.0
    weight_corroboracao: float = 20.0
    weight_atualidade: float = 15.0
    weight_validacao_humana: float = 15.0

    # Single routing threshold — binary Mar/DLQ gate (D-02).
    # score >= threshold_mar → "mar"; everything below → "dlq" (no descarte band).
    # Re-calibrate on real BA data before national fan-out.
    # Env override: BRAVE_SCORE_THRESHOLD_MAR
    threshold_mar: float = 70.0

    # Env override: BRAVE_SCORE_SCORE_VERSION
    score_version: str = "v1.1"

    model_config = SettingsConfigDict(env_prefix="BRAVE_SCORE_")


class LLMConfig(BaseSettings):
    """LLM provider configuration.

    Primary slug + ordered fallback list pinned in config (D-10).
    provider_data_collection must be 'deny' at all times — asserted in tests.
    """

    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    # No alias: with env_prefix the key resolves ONLY from BRAVE_LLM_OPENROUTER_API_KEY.
    # An alias would let a bare `openrouter_api_key` env var shadow the prefixed key
    # (secret-shadowing, CR-02). field name + populate_by_name still allows kwargs.
    openrouter_api_key: str = Field(default="")

    # Primary slug validated for Mode.Tools + function-calling before use
    deepseek_primary_slug: str = "deepseek/deepseek-chat"
    deepseek_fallback_slugs: list[str] = ["deepseek/deepseek-v3.2"]

    # Enforce on every OpenRouter request body — NEVER "default"
    provider_data_collection: str = "deny"

    # Enforcing daily cost ceiling (CostGuardError on breach, not advisory)
    usd_daily_budget: float = 50.0

    # Anthropic (Claude Sonnet — Phase 3 WhatsApp; stubbed in Phase 1)
    # No alias (CR-02): resolves ONLY from BRAVE_LLM_ANTHROPIC_API_KEY.
    anthropic_api_key: str = Field(default="")

    # Google AI Studio (Gemini direct) — the cascade copywriter's writer since the Flex tier
    # was measured (docs/poc/gemini-viability.md §30). No alias (CR-02): resolves ONLY from
    # BRAVE_LLM_GEMINI_API_KEY. D-04 does not apply here: the paid tier does not train on
    # prompts, so an active billing account is an operational prerequisite of this key.
    gemini_api_key: str = Field(default="")
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    # flex = -50% price, but 21/100 calls took a 503 when measured; generate() tries Flex once
    # and falls back to standard. "standard" switches Flex off.
    gemini_service_tier: Literal["flex", "standard"] = "flex"
    # Ceiling on the single Flex attempt before the standard fallback (Flex p95 was 172 s).
    gemini_flex_timeout_s: float = 60.0

    model_config = SettingsConfigDict(env_prefix="BRAVE_LLM_", populate_by_name=True)


class DBConfig(BaseSettings):
    """Database and cache configuration.

    url is required — must be provided via BRAVE_DB_URL environment variable.
    Uses psycopg 3 driver (D-19): postgresql+psycopg://...
    """

    url: str  # Required — no default; set BRAVE_DB_URL
    redis_url: str = "redis://localhost:6379/0"

    model_config = SettingsConfigDict(env_prefix="BRAVE_DB_")


class WebhookConfig(BaseSettings):
    """Webhook authentication configuration.

    BRAVE_WEBHOOK_SECRET signs the error-report webhook: X-Webhook-Signature is
    HMAC-SHA256(secret, "<X-Webhook-Timestamp>." + raw body), checked in constant time and
    within ``max_skew_seconds`` of now. Never logged.
    BRAVE_WEBHOOK_ALLOW_LEGACY_SECRET (default true) also accepts the old static
    X-Webhook-Secret header alone, for the zero-downtime switch; set it to false once
    norteia-api signs every call.
    """

    secret: str = Field(default="", description="HMAC key (and the legacy X-Webhook-Secret)")
    allow_legacy_secret: bool = True
    max_skew_seconds: int = 300

    model_config = SettingsConfigDict(env_prefix="BRAVE_WEBHOOK_")


class StewardConfig(BaseSettings):
    """Steward authentication for mutating DLQ endpoints (T-02-06-01 / CR-01).

    BRAVE_STEWARD_SECRET gates the DLQ reprocess/validate/validate-batch/descarte
    endpoints — these promote records to Mar and push to the production norteia-api,
    a write-to-production trust boundary. Compared with hmac.compare_digest
    (constant-time) — never logged. Fail-closed: an unset secret rejects all callers.

    Phase 4 (DASH-06) replaces this with the dashboard's Bearer-header auth; this is
    the minimal internal guard so the boundary is not open before then.
    """

    secret: str = Field(default="", description="Shared secret for X-Steward-Secret header")

    model_config = SettingsConfigDict(env_prefix="BRAVE_STEWARD_")


class DashboardConfig(BaseSettings):
    """Dashboard Bearer-header auth (DASH-06, D-02).

    BRAVE_DASHBOARD_BEARER_TOKEN gates the read-only dashboard endpoints (and,
    either-or with X-Steward-Secret, the mutation endpoints the BFF drives).
    Compared with hmac.compare_digest (constant-time) — never logged. Fail-closed:
    an unset token rejects all callers. Single operator token this milestone
    (multi-user/RBAC deferred).

    No env-var alias (CR-02 secret-shadowing rule): the token resolves from the
    exact BRAVE_DASHBOARD_BEARER_TOKEN name only.
    """

    bearer_token: str = Field(default="", description="Shared operator Bearer token")

    model_config = SettingsConfigDict(env_prefix="BRAVE_DASHBOARD_")


class WhatsAppConfig(BaseSettings):
    """WhatsApp BSP configuration (Twilio launch path, D-09).

    No env-var aliases (CR-02): each field resolves from its exact BRAVE_WA_ prefixed
    name only. An alias would let a bare env var shadow the prefixed key (secret-shadowing).

    Env prefix: BRAVE_WA_
      BRAVE_WA_TWILIO_ACCOUNT_SID
      BRAVE_WA_TWILIO_AUTH_TOKEN
      BRAVE_WA_FROM_NUMBER
      BRAVE_WA_MESSAGING_SERVICE_SID
      BRAVE_WA_APPROVED_TEMPLATES   (JSON list string)
    """

    twilio_account_sid: str = Field(
        default="",
        description="Twilio account SID for WhatsApp Business API (starts with AC...).",
    )
    twilio_auth_token: str = Field(
        default="",
        description="Twilio auth token for WhatsApp API. Never logged.",
    )
    from_number: str = Field(
        default="",
        description="WhatsApp sender number in E.164 format (e.g. +5511999999999).",
    )
    messaging_service_sid: str = Field(
        default="",
        description="Twilio MessagingServiceSid for template sending (starts with MG...).",
    )
    approved_templates: list[str] = Field(
        default_factory=list,
        description=(
            "Allowlist of pre-registered BSP template names. "
            "ComplianceError raised if template not in this list (D-11)."
        ),
    )

    model_config = SettingsConfigDict(env_prefix="BRAVE_WA_", populate_by_name=True)


class RampConfig(BaseSettings):
    """WhatsApp volume ramp configuration (D-07, RESEARCH.md Pitfall 4).

    Global portfolio-wide daily cap is the primary constraint (Oct 2025 portfolio limits:
    new portfolios start at 250 unique contacts/24h — ramp conservatively below this).
    Per-UF cap is an optional additional layer layered on top.

    No env-var aliases (CR-02).

    Env prefix: BRAVE_WA_RAMP_
      BRAVE_WA_RAMP_DAILY_CAP
      BRAVE_WA_RAMP_QUALITY_PAUSE_THRESHOLD
    """

    daily_cap: int = Field(
        default=50,
        description=(
            "Max outreach sends per UTC day across the whole portfolio "
            "(BRAVE_WA_RAMP_DAILY_CAP). Conservative default: 50 (well under the "
            "250 cold-start portfolio limit). Ramp up as quality rating improves."
        ),
    )
    quality_pause_threshold: str = Field(
        default="RED",
        description=(
            "Quality rating level that triggers auto-pause "
            "(BRAVE_WA_RAMP_QUALITY_PAUSE_THRESHOLD). "
            "Values: RED | YELLOW. RED = pause all sends; YELLOW = reduce cap 50%."
        ),
    )

    model_config = SettingsConfigDict(env_prefix="BRAVE_WA_RAMP_", populate_by_name=True)


class TripAdvisorConfig(BaseSettings):
    """TripAdvisor GraphQL scraper configuration (TA-01).

    Controls the Playwright DataDome session bootstrap, httpx persisted-query
    client, proxy seam, and IBGE municipality resolver thresholds.

    No env-var aliases (CR-02): each field resolves from its exact BRAVE_TA_
    prefixed name only.

    Env prefix: BRAVE_TA_
      BRAVE_TA_PROXY_URL             — residential proxy URL (empty = no proxy)
      BRAVE_TA_SESSION_TTL           — DataDome cookie TTL in seconds (default 1800)
      BRAVE_TA_QUERY_ID_OVERRIDE     — JSON dict of queryId overrides (e.g. {"destinations": "abc"})
      BRAVE_TA_IBGE_MATCH_THRESHOLD  — rapidfuzz token_sort_ratio cutoff (default 88)
      BRAVE_TA_IBGE_MAX_DISTANCE_KM  — haversine fallback radius in km (default 15.0)
      BRAVE_TA_PAGE_THROTTLE_SECONDS — sleep between sequential -oa{N}- page GETs (default 2.0)
      BRAVE_TA_ATTRACTIONS_TRANSIENT_MAX_RETRIES — bounded retries on AttractionsFusion soft-failure (default 3)
      BRAVE_TA_ATTRACTIONS_TRANSIENT_RETRY_SLEEP_SECONDS — sleep between transient retries (default 1.0)
    """

    proxy_url: str = Field(
        default="",
        description=(
            "Residential proxy URL for DataDome bypass (e.g. 'http://user:pass@proxy:port'). "
            "Empty string = no proxy (dev default). Never emitted in logs — T-11-01-01."
        ),
    )
    session_ttl: int = Field(
        default=1800,
        description=(
            "DataDome session cookie TTL in seconds (BRAVE_TA_SESSION_TTL). "
            "Conservative default: 1800s (30 min). Tune based on empirical cookie expiry."
        ),
    )
    query_id_override: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Override map for GraphQL queryIds (BRAVE_TA_QUERY_ID_OVERRIDE). "
            "Keys: 'destinations', 'attractions'. Set when TA rotates queryIds "
            "faster than the live-capture bootstrap can recover."
        ),
    )
    ibge_match_threshold: int = Field(
        default=88,
        description=(
            "rapidfuzz token_sort_ratio cutoff for IBGE municipality name matching "
            "(BRAVE_TA_IBGE_MATCH_THRESHOLD). Values below 80 risk false matches."
        ),
    )
    ibge_max_distance_km: float = Field(
        default=15.0,
        description=(
            "Haversine distance threshold in km for the IBGE coordinate fallback "
            "(BRAVE_TA_IBGE_MAX_DISTANCE_KM). Used when name fuzzy-match falls below threshold."
        ),
    )
    page_throttle_seconds: float = Field(
        default=2.0,
        description=(
            "Seconds to sleep between sequential -oa{N}- attractions page GETs "
            "(BRAVE_TA_PAGE_THROTTLE_SECONDS). DataDome endurance + politeness on "
            "the 334-page full-Brazil sweep. 0 disables throttling (tests)."
        ),
    )
    keepalive_interval_seconds: int = Field(
        default=600,
        description=(
            "Keep-alive beat interval in seconds (BRAVE_TA_KEEPALIVE_INTERVAL_SECONDS). "
            "Default 600s (10 min) — well under session_ttl/2=900s for a safe margin. "
            "Set 0 to disable (beat will still fire but skip when no session)."
        ),
    )
    # CR-02: NO Field(alias=...) — resolves ONLY from BRAVE_TA_KEEPALIVE_INTERVAL_SECONDS.
    attractions_transient_max_retries: int = Field(
        default=3,
        description=(
            "Bounded retry count for AttractionsFusion soft-failures "
            "(BRAVE_TA_ATTRACTIONS_TRANSIENT_MAX_RETRIES). AttractionsFusion "
            "intermittently returns HTTP 200 with Result[0].status.success==false "
            "for a VALID geoId; retrying the identical request succeeds. This bounds "
            "the retries so a persistently-failing geo returns [] after max_retries+1 "
            "calls (T-has-01) — no unbounded loop. Set 0 to disable retries."
        ),
    )
    attractions_transient_retry_sleep_seconds: float = Field(
        default=1.0,
        description=(
            "Seconds to sleep between AttractionsFusion transient retries "
            "(BRAVE_TA_ATTRACTIONS_TRANSIENT_RETRY_SLEEP_SECONDS). Set 0 in tests to "
            "keep the offline suite fast."
        ),
    )
    # CR-02: NO Field(alias=...) — both resolve ONLY from their exact BRAVE_TA_ names.

    model_config = SettingsConfigDict(env_prefix="BRAVE_TA_")
    # CR-02: NO Field(alias=...) anywhere in this class.


class NominatimConfig(BaseSettings):
    """OpenStreetMap Nominatim geocoder configuration (TA-14).

    No env-var aliases (CR-02): each field resolves from its exact BRAVE_NOMINATIM_
    prefixed name only.

    Env prefix: BRAVE_NOMINATIM_
      BRAVE_NOMINATIM_BASE_URL             — Nominatim search endpoint (default public OSM)
      BRAVE_NOMINATIM_USER_AGENT           — identifiable UA string (required by policy)
      BRAVE_NOMINATIM_MIN_REQUEST_INTERVAL — seconds between requests (default 1.1)
      BRAVE_NOMINATIM_CACHE_TTL            — geocode Redis TTL seconds (default 2592000 = 30d)
      BRAVE_NOMINATIM_TIMEOUT_SECONDS      — httpx timeout (default 15)
    """

    base_url: str = Field(
        default="https://nominatim.openstreetmap.org/search",
        description=(
            "Nominatim search endpoint (BRAVE_NOMINATIM_BASE_URL). "
            "Override for a self-hosted instance."
        ),
    )
    user_agent: str = Field(
        # No company name in any crawl/fetch identity (project rule); a contact can be added
        # through the env var when a service's policy asks for one.
        default="territorial-geocoder/1.0",
        description=(
            "HTTP User-Agent sent to Nominatim (BRAVE_NOMINATIM_USER_AGENT). "
            "Required by Nominatim usage policy — must be identifiable."
        ),
    )
    min_request_interval: float = Field(
        default=1.1,
        description=(
            "Minimum seconds between consecutive Nominatim requests "
            "(BRAVE_NOMINATIM_MIN_REQUEST_INTERVAL). Policy: ≤1 req/s; 1.1 adds margin."
        ),
    )
    cache_ttl: int = Field(
        default=86_400 * 30,
        description=(
            "Redis TTL for cached geocode results in seconds "
            "(BRAVE_NOMINATIM_CACHE_TTL). Default 30 days — geocodes are stable."
        ),
    )
    timeout_seconds: float = Field(
        default=15.0,
        description="httpx request timeout in seconds (BRAVE_NOMINATIM_TIMEOUT_SECONDS).",
    )

    model_config = SettingsConfigDict(env_prefix="BRAVE_NOMINATIM_")
    # CR-02: NO Field(alias=...) anywhere in this class.


class ImagesConfig(BaseSettings):
    """Image lane (Wikidata + Wikimedia Commons → Brave archive → norteia-api).

    Env prefix: BRAVE_IMAGES_ (no aliases, CR-02). The R2 fields are read only when
    ``store == "r2"``; their values never leave the process (exclude=True).
    """

    # Wikimedia's User-Agent policy: no UA or a library UA gets 403. No company name in any
    # crawl/fetch identity (project rule); BRAVE_IMAGES_USER_AGENT can add a contact.
    user_agent: str = "territorial-research-images/1.0"
    wdqs_url: str = "https://query.wikidata.org/sparql"
    commons_api: str = "https://commons.wikimedia.org/w/api.php"
    # Requests to each Wikimedia service (WDQS, Commons API, upload) go out in series, this
    # far apart; the three services overlap.
    min_interval_s: float = 1.0
    # Entities in flight at once in a chunk: enough to keep the three services busy (each
    # stays serial in WikimediaClient, so more only queues). Each one holds a pooled DB
    # connection through its downloads, so it stays under the engine pool (5 + 10 overflow).
    concurrency: int = Field(default=3, ge=1, le=10)
    timeout_seconds: float = 60.0
    max_attempts: int = 5
    backoff_s: float = 2.0
    around_km: float = 5.0
    name_km: float = 30.0
    name_area_km: float = 100.0
    gallery_max: int = 5
    # The upload server only renders its standard widths; any other width is a 400.
    thumb_width: Literal[250, 330, 960, 1280, 1920] = 1920
    store: Literal["local", "r2"] = "local"
    local_dir: str = "var/images"
    r2_endpoint: str = Field(default="", exclude=True)
    r2_bucket: str = Field(default="", exclude=True)
    r2_access_key_id: str = Field(default="", exclude=True)
    r2_secret_access_key: str = Field(default="", exclude=True)

    model_config = SettingsConfigDict(env_prefix="BRAVE_IMAGES_")


class EngineConfig(BaseModel):
    """Engine operator-mode overlay (Phase D, config_settings key ``engine.mode``).

    ``mode`` default DESLIGADO makes the clean/seeded base start with the motor OFF:
    on a fresh "carga inicial" base seed_default_config writes this into the
    ``config_settings`` engine.mode row, and get_status(session=...) self-heals Redis
    from it, so no sweep auto-dispatches until an operator turns the engine on. This is
    a plain BaseModel (not BaseSettings): it has no env precedent and is populated only
    by the config_settings overlay (brave.config.runtime.load_effective_config) or its
    code default.

    IMPORTANT: the LIVE operator mode remains Redis-authoritative
    (brave.core.engine get_mode/set_mode drives dispatch + the Kanban card
    edit-lock). This field is the CONFIGURED default surfaced in the effective-config
    snapshot; it is NOT wired into dispatch in this phase (behavior-neutral).
    """

    mode: str = "DESLIGADO"


def _default_sources() -> dict[str, bool]:
    """Collection-lane enablement defaults (Phase D).

    The ``default`` (Google Places) lane ships DORMANT — its Mtur destino seed is
    retired and Places always costs, so it stays disabled until re-enabled via
    config; ``tripadvisor`` is the live lane. Kept as a module-level factory (not a
    lambda) so the mutable default is a fresh dict per AppConfig instance.
    """
    return {"default": False, "tripadvisor": True}


class AppConfig(BaseSettings):
    """Composite application configuration.

    Aggregates ScoreConfig, LLMConfig, WhatsAppConfig, RampConfig as nested models.
    Also exposes top-level feature flags.
    """

    score: ScoreConfig = Field(default_factory=ScoreConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    whatsapp: WhatsAppConfig = Field(default_factory=WhatsAppConfig)
    ramp: RampConfig = Field(default_factory=RampConfig)
    tripadvisor: TripAdvisorConfig = Field(default_factory=TripAdvisorConfig)
    nominatim: NominatimConfig = Field(default_factory=NominatimConfig)
    images: ImagesConfig = Field(default_factory=ImagesConfig)

    # Per-source enable flags (Phase D overlay key ``source.<name>.enabled``).
    # Both known lanes enabled by default → effective config == pre-Phase-D behavior.
    # brave.config.runtime.enabled_sources() reads this. The LIVE single-source
    # *selector* stays Redis-authoritative (brave.core.engine get_source/set_source);
    # this is the registered/enabled overlay only, consumed in a later phase.
    sources: dict[str, bool] = Field(default_factory=_default_sources)
    engine: EngineConfig = Field(default_factory=EngineConfig)

    # run_real_externals=True enables real API calls (tests and CI default to False)
    run_real_externals: bool = False

    # description_enrichment_enabled gates the TourismCopywriter sub-step INSIDE the Places
    # enrichment agent (Google Places editorialSummary + web_search → Norteia-voice prose).
    # When False the copywriter is skipped → Places still writes hours/distrito/liveness and
    # the record advances, but no descricao_editorial + ZERO copywriter LLM/web-search spend.
    # Overlay key ``description_enrichment_enabled`` (brave.config.runtime); toggled in the
    # /painel config surface. Defaults True (production behavior unchanged).
    description_enrichment_enabled: bool = True

    # atrativo_voice_model_slug: Anthropic model for the TourismCopywriter. A Sonnet slug —
    # the server-side web_search tool runs there. (Was MelhoresDestinosConfig.voice_model_slug.)
    atrativo_voice_model_slug: str = "claude-sonnet-5-5"

    # places_enrichment_enabled gates the Google Places enrichment lane for TA atrativos
    # (Text Search → place_id → opening hours + review-recency liveness). When False the
    # enrich task uses the Null Places client → TA floor kept, record still advances,
    # ZERO Google Places spend. Overlay key ``places_enrichment_enabled``
    # (brave.config.runtime); toggled in the /painel config surface. Defaults True.
    places_enrichment_enabled: bool = True

    # images_enrichment_enabled gates the image lane (engine action "images", brave.images_uf):
    # Wikidata + Commons photos into the Brave archive. It does not gate the push (that is
    # images_push_enabled). Off by default. Overlay key ``images_enrichment_enabled``.
    images_enrichment_enabled: bool = False

    # images_push_enabled gates push_pending_media, the photo outbox to norteia-api: while
    # False the archived photos stay pending (no POST) until someone reviews them and turns
    # it on — the next 15-min beat then sends them. Off by default. Overlay key
    # ``images_push_enabled``.
    images_push_enabled: bool = False

    # editorial_enabled gates the editorial lane's crawl and paid extraction
    # (brave.editorial_crawl_uf / brave.editorial_submit_batches): blog posts → LLM → the
    # attraction/destination editorial columns. Collect, resolve and the destination outbox
    # are not gated by it (batches already in flight must still land). Off by default.
    # Overlay key ``editorial_enabled`` (brave.config.runtime).
    editorial_enabled: bool = False

    # editorial_push_enabled gates brave.push_editorial_destinations, the outbox of the
    # destination editorial columns: while False the rows stay pending, nothing is POSTed.
    # Off by default. Overlay key ``editorial_push_enabled``.
    editorial_push_enabled: bool = False
    # editorial_destination_cleared_enabled: send a destination's tombstones (columns the API
    # holds whose claim is gone) in ``editorial_cleared``. OFF until norteia-api's destination
    # ingest accepts the key (norteia-api#306): today Laravel drops it, so sending it would only
    # bake it into push_hash. Off, tombstones stay out of the payload AND of its digest; turned
    # on, the payload changes and every row already sent with a tombstone is sent again.
    editorial_destination_cleared_enabled: bool = False

    # Pinned Anthropic slug of the editorial extraction (Message Batches); defaults to the
    # same Sonnet the copywriter uses. editorial_batch_size caps the posts per batch and
    # editorial_est_usd_per_post is the batch-rate USD reserved per post at submit (settled
    # against the real bill at collect) — see brave/domains/editorial/extract_batch.py. These
    # are the single source of both values (the lane, the tasks and editorial-status read
    # them from here). Sizing: a post body is ~3k tokens; with the system prompt + tool schema
    # ~6k in and up to ~4k out ≈ $0.026 at batch rates on claude-sonnet-5-5 ($2/$10 per MTok).
    # 0.06 rounds UP on purpose (under-reserving lets a batch commit past the daily budget);
    # 50 posts reserve $3.00, well inside a default-budget day. editorial_expected_usd_per_post
    # is that ~$0.026 expectation, shown by editorial-status next to the reservation ceiling.
    editorial_model_slug: str = "claude-sonnet-5-5"
    editorial_batch_size: int = 50
    editorial_est_usd_per_post: float = 0.06
    editorial_expected_usd_per_post: float = 0.026

    # Web validation of the PERISHABLE editorial facts of posts over a year old
    # (brave/domains/editorial/validate.py): Gemini 2.5 Flash direct (Google AI Studio) with
    # Grounding with Google Search, one call per entity. Off by default: it is paid, and the
    # resolver holds those facts as ``pending_validation`` (never sent) until it runs.
    # editorial_validate_est_usd_per_entity is the single source of the cost gate that
    # editorial-status prints before anyone turns this on: ~6k tokens in + 0.5k out
    # (~$0.003 at $0.30/$2.50 per MTok) + the grounding fee ($35 per 1,000 grounded prompts =
    # $0.035; the 1,500 free requests a day are not counted on) ≈ $0.038, rounded up.
    # editorial_validate_batch_size caps the entities one task run checks. Overlay key
    # ``editorial_validate_enabled``.
    # NOTE (2026-11-12): Google lists gemini-2.5-flash as deprecated — from 2026-12-01 requests
    # route to Gemini 3.5 Flash-Lite, and Gemini 3+ bills grounding per search QUERY ($14 per
    # 1,000) instead of per prompt ($35 per 1,000). The slug is configurable on purpose and is
    # NOT changed here (a model swap is the user's call): a new slug needs a row in
    # brave/clients/llm.py ``_GEMINI_PRICES_USD_PER_MTOK`` (else the task refuses to run:
    # ``gemini_is_priced``), the new grounding fee in ``_GEMINI_GROUNDING_USD_PER_PROMPT`` (and
    # a per-query count if it is a Gemini 3 model) and a fresh editorial_validate_est_usd_per_entity.
    # editorial_validate_search picks the web search (validate.py): "parallel" (default) is one
    # Parallel /v1/search per entity ($0.001) + Gemini without a search tool (~5k tokens in,
    # ~0.5k out ≈ $0.003) ≈ $0.004, rounded up to $0.008; "google" is the grounded call above
    # (≈ $0.04 per entity). Measured on the ES pilot, 2026-11-24 (113 grounded calls, $4.52).
    editorial_validate_enabled: bool = False
    editorial_validate_search: Literal["parallel", "google"] = "parallel"
    # gemini-3.5-flash-lite since 2026-11-24 (gemini-2.5-flash is routed to it from 2026-12-01):
    # benchmarked on the ES validation — more conservative (an unsure fact is sem_evidencia).
    editorial_validate_model_slug: str = "gemini-3.5-flash-lite"
    editorial_validate_batch_size: int = 40
    editorial_validate_est_usd_per_entity: float = 0.008
    # Failed attempts (call error, unreadable answer, a skipped fact) a claim tolerates before it
    # becomes ``validation_failed``: kept, never sent, not paid for again until reopened.
    editorial_validate_max_attempts: int = 3

    # editorial_sources: the document sources whose claims the resolver turns into values (and
    # so into the push). Since 2026-11-24 only the web source: the blog (viagensecaminhos)
    # blocks crawlers and is no longer used — its claims stay in Brave, they just back nothing.
    # ``mtur`` (the seed spreadsheets, scripts/mtur_seed_import.py) and ``copy_destino`` (the
    # destination copywriter, scripts/destino_copy.py) joined on 2026-12-01.
    editorial_sources: list[str] = ["web_parallel", "mtur", "copy_destino"]

    # Editorial source "web" (brave/domains/editorial/web.py): one Parallel search + one Gemini
    # call per Mar attraction write the pushed editorial columns from public pages. Off by
    # default, and only ever run for the UFs in editorial_web_ufs (env EDITORIAL_WEB_UFS, a JSON
    # list): nothing runs for a UF that is not listed, whatever the flag says.
    # editorial_web_est_usd_per_attraction: $0.001 search + ~$0.002 Gemini (ES pilot), rounded up.
    # Overlay key ``editorial_web_enabled``.
    editorial_web_enabled: bool = False
    editorial_web_ufs: list[str] = []
    editorial_web_model_slug: str = "gemini-3.5-flash-lite"
    editorial_web_batch_size: int = 50
    editorial_web_refresh_days: int = 365
    editorial_web_est_usd_per_attraction: float = 0.005

    # Editorial source "copy_destino" (brave/domains/editorial/destino_copy.py): one Parallel
    # search + one Gemini call write a destination's ``description`` in the Norteia voice. Paid
    # and manual only (scripts/destino_copy.py, after the user's ok): no beat, no task.
    # destino_copy_model: same default as atrativo_cascade_model (env DESTINO_COPY_MODEL).
    # destino_copy_est_usd_per_entity: $0.001 search + ~$0.002 Gemini Flex, rounded up.
    destino_copy_model: str = "gemini-3.5-flash-lite"
    destino_copy_est_usd_per_entity: float = 0.004

    # atrativo_description_batch_enabled moves description writing off the synchronous
    # path: when True the INLINE copywriter is switched off and descriptions are instead
    # written asynchronously by the Message Batches lane (50% off tokens, up to 24h
    # latency), so a record reaches Mar-eligibility before its prose exists. When False
    # (default) the inline copywriter runs — that is ALL this flag controls: inline
    # copywriter on/off.
    # It does NOT restore the pre-batch inline behavior. In the same change, the shared
    # WEB_SEARCH_TOOL gained user_location, and brave.clients.llm now adds the $10/1,000
    # web_search fee to usd_cost — which feeds record_spend. So on the INLINE path too,
    # grounding changed and the RECORDED cost per description rose by ~30%: the $10/day guard
    # now trips after ~109 descriptions, not ~139. If you are debugging a mid-sweep
    # CostGuardError, that is why — flipping this flag off will not take it back.
    # (max_uses was NOT lowered: it stays 3 in copywriter.py, set an hour earlier on measured
    # traffic — 2 searches every time, so the cap never binds and the cost math is unchanged.)
    # Overlay key ``atrativo_description_batch_enabled`` (brave.config.runtime).
    #
    # Measured (5 live copywriter calls, famous and obscure atrativos alike): EXACTLY 2 web
    # searches per description on every record, and stop_reason always end_turn — the
    # pause_turn resume path never fires for this workload in production. Real all-in unit
    # cost is therefore ~$0.09–0.12 per atrativo, not the ~$0.07 the old tokens-only figure
    # suggested, and it is HIGHER for obscure attractions (their searches return more
    # material to read). Size any budget/batch estimate off those numbers.
    atrativo_description_batch_enabled: bool = False

    # atrativo_description_cascade_enabled switches the INLINE copywriter from Sonnet +
    # server-side web_search to the cascade (docs/poc/gemini-viability.md §23-§25): the lane
    # searches Tavily itself (2 queries), refuses to write when the results do not mention the
    # atrativo (mention gate — no model call), writes with Haiku 4.5 and NO tool, and parks
    # prose below grounding.MIN_GROUNDEDNESS as a steward-review draft + DLQ instead of writing
    # descricao_editorial. Measured: ~$0.021/atrativo against $0.075-0.12 on the web_search route.
    # It does NOT control whether descriptions are written at all (description_enrichment_enabled
    # does), and does NOT touch the Message Batches lane — with atrativo_description_batch_enabled
    # on, the inline copywriter is off and this flag has no effect. Needs TAVILY_API_KEY; a
    # missing key fails the client build, which disables inline enrichment for that sweep
    # (logged as inline_enrichment_build_failed) rather than falling back to the costly route.
    # Overlay key ``atrativo_description_cascade_enabled`` (brave.config.runtime). Default off.
    atrativo_description_cascade_enabled: bool = False

    # TAVILY_API_KEY — the cascade's search provider. exclude=True keeps it out of the Redis
    # config snapshot (model_dump_json); readers take it from the env-built AppConfig().
    tavily_api_key: str = Field(default="", exclude=True)

    # PARALLEL_API_KEY — the cascade's search provider since §29 (replaced Tavily). Same
    # exclude=True rule. A missing key fails the client build like Tavily's did.
    parallel_api_key: str = Field(default="", exclude=True)
    # PARALLEL_SEARCH_MODE — turbo | fast | basic | advanced. turbo measured best on the 140
    # TA atrativos (135 approved vs 128 fast, p95 0.8 s, $0.001/request). Env-only.
    parallel_search_mode: str = "turbo"
    # ATRATIVO_CASCADE_MODEL — the cascade writer: gemini-3.5-flash-lite since 2026-12-01 (the
    # model the validation and the web source use; Google routes gemini-2.5-flash to it from that
    # date). A bare "gemini-*" slug goes to Google AI Studio direct (BRAVE_LLM_GEMINI_API_KEY,
    # Flex tier); "vendor/model" goes to OpenRouter, so "google/gemini-2.5-flash" (or another
    # "google/gemini-*") is the rollback without a deploy. Env-only.
    atrativo_cascade_model: str = "gemini-3.5-flash-lite"

    # places_match_max_distance_km: Text-Search match radius (km) between the atrativo's
    # coordinates and a candidate Google place. The name threshold (rapidfuzz ≥85) is the
    # PRIMARY guard; this only disambiguates + rejects a gross wrong-city match. Kept
    # generous (20 km) because TA coords are often geocode-drifted toward the município
    # seat while the attraction sits in an outlying distrito (e.g. Arraial d'Ajuda ~8 km
    # from Porto Seguro seat) — a tight radius would silently skip correct matches.
    places_match_max_distance_km: float = 20.0

    # places_refresh_daily_limit caps brave.refresh_places (daily beat): how many atrativos
    # get their Place Details re-fetched per day — one Enterprise+Atmosphere SKU each
    # (~US$25/1,000 past the 1,000/month free tier, shared with first-time enrichment).
    # 200/day ≈ 6k calls/month. 0 turns the refresh off. Env-only.
    places_refresh_daily_limit: int = 200

    # Google Places spend caps, both PER API KEY (counters named by a hash of
    # BRAVE_PLACES_API_KEY, see cost_guard) and separate from llm.usd_daily_budget so a
    # Places sweep cannot starve the LLM lanes. Checked BEFORE every paid Places call
    # (RealPlacesClient) — no call made:
    #   places_total_usd_cap — the key's credit, never resets (default = the US$300 trial
    #     credit) → ProviderBalanceError: pause; the operator swaps the key (the new key
    #     starts from zero) and resumes. Env-only (PLACES_TOTAL_USD_CAP).
    #   places_daily_usd_cap — per UTC day throttle → CostGuardError: pause, auto-resumed
    #     by the beat the next UTC day. Env-only (PLACES_DAILY_USD_CAP).
    places_total_usd_cap: float = 300.0
    places_daily_usd_cap: float = 300.0

    # places_provider: "google" (default, unchanged) = Text Search Pro + Details Enterprise;
    # "hybrid" = Apify crawler-google-places (search, hours/phone/site, closed flags and the
    # NEWEST review — Places (New) sorts reviews by relevance) + Google Details Essentials
    # only (place_id/location/types/address, US$5/1k). Env-only (PLACES_PROVIDER).
    places_provider: Literal["google", "hybrid"] = "google"
    # Apify actor and how many reviews it scrapes per place (newest first; 1 proves liveness).
    apify_actor_id: str = "compass~crawler-google-places"
    apify_max_reviews: int = 1
    # Apify spend caps (brave:cost:apify:* counters, see cost_guard), checked BEFORE each run
    # with its projected cost: daily → CostGuardError (auto-resumed next UTC day); total →
    # ProviderBalanceError (operator raises it / recharges, never auto-resumed). The token is
    # BRAVE_APIFY_API_KEY, read by the client factory — not a settings field.
    # Daily below total: the total is checked first and counts every day's spend, so a daily
    # cap >= total could never trip (every stop would wait for the operator).
    apify_daily_usd_cap: float = 2.0
    apify_total_usd_cap: float = 5.0

    # TripAdvisor backfill (brave.backfill_ta_atrativos): completes the bulk listing's
    # records (TA geo + recency, then Places) in batches inside an engine run. Env-only.
    #   ta_backfill_enabled — the bulk sweep chains into it when done, and the beat restarts
    #     it after a daily-cap pause; off = only the manual trigger (endpoint/CLI) runs it.
    #   ta_backfill_batch_size — records per link (one link ≈ batch × (2 TA calls + Places)).
    #   ta_backfill_throttle_seconds — extra pause between records; each TA call is already
    #     paced by BRAVE_TA_PAGE_THROTTLE_SECONDS, so 0 by default.
    ta_backfill_enabled: bool = True
    ta_backfill_batch_size: int = Field(default=25, ge=1)
    ta_backfill_throttle_seconds: float = Field(default=0.0, ge=0.0)

    model_config = SettingsConfigDict(env_prefix="")

    @classmethod
    def load(cls, db_url: str | None = None) -> "AppConfig":
        """Load AppConfig, optionally overriding the DB URL.

        DBConfig is not nested directly because it has a required field (url).
        Load it separately with ``DBConfig()`` (env ``BRAVE_DB_URL``).
        """
        return cls()
