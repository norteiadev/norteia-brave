"""SQLAlchemy 2.0 declarative models for the three medallion layers and observability tables.

Tables (D-01):
  - nascente_records  — immutable raw payload store
  - rio_records       — mutable working area (dedup/normalize/score/route)
  - mar_records       — canonical published store
  - llm_generations   — LLM call observability (D-20)
  - audit_log         — steward + pipeline audit trail (D-21, OBS-04)
  - poison_quarantine — Celery poison messages (separate from reliability DLQ)
  - consent_log       — LGPD consent and opt-out log per contact (COMP-01, D-11)

Key design decisions implemented here:
  D-01: Table-per-layer (not a mega-table with a state column)
  D-02: DLQ and descarte are routing values (routing/sub_state) within rio_records
  D-03: Versioning by supersession (superseded_by FK); never mutate-in-place
  D-04: Nascente columns: source, source_ref, entity_type, uf, payload, content_hash, version
  D-13: score_version column on RioRecord and MarRecord
  D-19: psycopg 3 driver (connection string postgresql+psycopg://...)
"""

import uuid
from datetime import UTC, date, datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    cast,
    event,
    func,
    literal_column,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    """Shared declarative base for all Brave models.

    Referenced by alembic/env.py as target_metadata = Base.metadata.
    """

    pass


# ---------------------------------------------------------------------------
# NascenteRecord — immutable raw payload store (D-01, D-04)
# ---------------------------------------------------------------------------


class NascenteRecord(Base):
    """Nascente layer: immutable raw source payload.

    Append-only. Once ingested, fields are NEVER updated in-place.
    Supersession by appending a new row + pointing superseded_by_id (D-03).
    """

    __tablename__ = "nascente_records"
    __table_args__ = (
        # One row per version (migration 0020): concurrent store_raw writers of the same
        # source_ref collide here instead of forking two "active" versions.
        Index("uq_nascente_source_ref_version", "source", "source_ref", "version", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    source_ref: Mapped[str] = mapped_column(
        String(256), nullable=False, index=True
    )
    entity_type: Mapped[str] = mapped_column(
        String(64), nullable=False
    )  # "destination" | "attraction"
    uf: Mapped[str] = mapped_column(String(2), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # Self-referential FK: points to the row that supersedes this one (D-03)
    superseded_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("nascente_records.id"),
        nullable=True,
    )

    # Relationship helpers (lazy-loaded; do not use in hot paths)
    superseded_by: Mapped["NascenteRecord | None"] = relationship(
        "NascenteRecord", foreign_keys=[superseded_by_id], remote_side="NascenteRecord.id"
    )

    def __repr__(self) -> str:
        return (
            f"<NascenteRecord id={self.id} source={self.source!r} "
            f"source_ref={self.source_ref!r} uf={self.uf!r}>"
        )


# ---------------------------------------------------------------------------
# RioRecord — mutable working area (D-01, D-02)
# ---------------------------------------------------------------------------


class RioRecord(Base):
    """Rio layer: deduplication, normalization, scoring, and routing.

    routing values (D-02):
      "in_progress" — being processed
      "mar"         — promoted to MarRecord (score ≥ threshold_mar)
      "dlq"         — reliability review DLQ (score < threshold_mar; binary score gate)
      "descarte"    — rejected by a non-score path (hard-descarte for CLOSED places,
                      steward reject, dedup discard). The score engine never emits it.

    sub_state is used by the Atrativos lane Phase 3 state machine; null for Destinos.
    """

    __tablename__ = "rio_records"
    __table_args__ = (
        # PARTIAL: descricao_batch_id is NULL for essentially every row, so a full B-tree
        # cannot serve submit's `IS NULL` predicate anyway (seq scan) while costing the size
        # of rio_records — and it would lock the whole table for its build. This one has a
        # few hundred entries and serves collect's DISTINCT over the non-null rows.
        Index(
            "ix_rio_records_descricao_batch_id",
            "descricao_batch_id",
            postgresql_where=text("descricao_batch_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    nascente_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("nascente_records.id"), nullable=False, index=True
    )
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    uf: Mapped[str] = mapped_column(String(2), nullable=False)
    municipio_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True
    )
    # Routing column (D-02): DLQ and descarte are values here, not separate tables
    routing: Mapped[str] = mapped_column(
        String(32), nullable=False, default="in_progress", index=True
    )
    dlq_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)
    # Sub-state for Atrativos (Phase 3); null for Destinos
    sub_state: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Last sub_state change, stamped by _stamp_sub_state_change below (every ORM writer).
    # NULL = unknown (rows older than migration 0017). Read by redispatch_stalled_chain.
    sub_state_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    normalized: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    # pgvector column for HNSW fuzzy dedup (D-07, D-08)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(1536), nullable=True)
    score: Mapped[float | None] = mapped_column(Numeric(5, 2), nullable=True)
    score_breakdown: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    # Weight-set identity stamp (D-13)
    score_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    canonical_key: Mapped[str | None] = mapped_column(
        String(256), nullable=True, unique=True
    )

    # Batched-description lane state (brave/domains/places/copy_batch.py). REAL COLUMNS,
    # deliberately NOT keys in `normalized`: any writer that rewrites the whole JSONB column
    # from a stale snapshot would erase a stamp living inside it, and the same records would
    # be submitted — and billed — a second time. (PlacesEnrichmentAgent did exactly that; it
    # now merges instead, but a column cannot be clobbered by the next one that forgets.)
    # Also makes in-flight batches queryable (the collector derives its worklist from here).
    # Indexed by the PARTIAL index in __table_args__, not index=True (which would emit a
    # full B-tree and drift from migration 0012).
    descricao_batch_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    descricao_batch_submitted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Relationship helpers
    nascente: Mapped["NascenteRecord"] = relationship("NascenteRecord", foreign_keys=[nascente_id])

    def __repr__(self) -> str:
        return (
            f"<RioRecord id={self.id} entity_type={self.entity_type!r} "
            f"uf={self.uf!r} routing={self.routing!r}>"
        )


# active_history: the old value is loaded even when the attribute was expired (after a
# commit), so a write of the same value is recognized and does not re-stamp.
@event.listens_for(RioRecord.sub_state, "set", active_history=True)
def _stamp_sub_state_change(target: RioRecord, value: Any, oldvalue: Any, _initiator: Any) -> None:
    """Stamp sub_state_changed_at whenever sub_state actually changes (any ORM writer)."""
    if value != oldvalue:
        target.sub_state_changed_at = datetime.now(UTC)


# ---------------------------------------------------------------------------
# MarRecord — canonical published store (D-01, D-03, D-15)
# ---------------------------------------------------------------------------


class MarRecord(Base):
    """Mar layer: canonical records published to norteia-api.

    source_ref is unique among ACTIVE rows only — idempotent push keyed by
    source_ref (D-15). Supersession appends a new active row and points the old
    row's superseded_by_id at it (D-03), so uniqueness must exclude superseded
    rows; enforced by the partial unique index uq_mar_active_source_ref.
    """

    __tablename__ = "mar_records"
    __table_args__ = (
        Index(
            "uq_mar_active_source_ref",
            "source_ref",
            unique=True,
            postgresql_where=text("superseded_by_id IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rio_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("rio_records.id"), nullable=False
    )
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    # Idempotent push keyed by source_ref (D-15); uniqueness enforced only on
    # active rows via partial index uq_mar_active_source_ref (see __table_args__)
    source_ref: Mapped[str] = mapped_column(
        String(256), nullable=False, index=True
    )
    canonical: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    provenance: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    reliability_score: Mapped[float] = mapped_column(Numeric(5, 2), nullable=False)
    # Weight-set identity stamp (D-13)
    score_version: Mapped[str] = mapped_column(String(64), nullable=False)
    # Self-referential FKs for supersession (D-03)
    parent_mar_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("mar_records.id"), nullable=True
    )
    # DEFERRABLE INITIALLY DEFERRED: supersession writes the new active row and
    # repoints the old row's superseded_by_id within one transaction; the self-FK
    # is validated at COMMIT so the in-flight circular reference is legal.
    superseded_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("mar_records.id", deferrable=True, initially="DEFERRED"),
        nullable=True,
    )
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # sha256 of the last payload norteia-api accepted (2xx) for this row; the push
    # tasks skip the POST while it matches. NULL = never pushed (or force a re-push).
    push_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pushed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Outbox bookkeeping (migration 0019, brave.core.mar.publication/sync): the last publish
    # attempt (dispatch backoff — no duplicate chains per tick), the API's permanent 4xx
    # rejection (kept out of the dispatch so it can't hog the cap), and when the row was
    # hidden on norteia-api because its Rio left 'mar' (retraction, F47).
    push_attempted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    push_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    retracted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Relationship helpers
    rio: Mapped["RioRecord"] = relationship("RioRecord", foreign_keys=[rio_id])

    def __repr__(self) -> str:
        return (
            f"<MarRecord id={self.id} entity_type={self.entity_type!r} "
            f"source_ref={self.source_ref!r} score={self.reliability_score}>"
        )


# ---------------------------------------------------------------------------
# LLMGeneration — observability: every LLM call logged (D-20, OBS-01)
# ---------------------------------------------------------------------------


class LLMGeneration(Base):
    """Records every LLM call for observability and cost tracking.

    The USD cost guard (OBS-02) uses Redis counters for the enforcing check;
    this table provides the historical audit trail.
    """

    __tablename__ = "llm_generations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    lane: Mapped[str] = mapped_column(String(64), nullable=False)
    model_slug: Mapped[str] = mapped_column(String(128), nullable=False)
    resolved_provider: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    usd_cost: Mapped[float] = mapped_column(Numeric(10, 6), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:
        return (
            f"<LLMGeneration id={self.id} lane={self.lane!r} "
            f"model={self.model_slug!r} cost={self.usd_cost}>"
        )


# ---------------------------------------------------------------------------
# AtrativoBusca — every paid cascade search, whole (docs/poc/gemini-viability.md §29)
# ---------------------------------------------------------------------------


class AtrativoBusca(Base):
    """One Parallel search the description cascade paid for, stored as the API returned it.

    WHY: descriptions are written with Gemini 2.5 Flash now and will be regenerated later with
    another model. Keeping the raw results lets that happen without paying the search again,
    and gives stewards the sources behind a draft.

    Keyed by ``canonical_key`` with NO foreign key: Rio rows are wiped by a reset-brave-db and
    rebuilt with the same canonical_key, and a paid search must survive that (the table is in
    the reset skill's REFERENCE_TABLES). One row per attempt, not per atrativo — the history
    stays; readers take the latest ``created_at``.
    """

    __tablename__ = "atrativo_buscas"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    canonical_key: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    # Snapshot of what was searched — regeneration must not depend on the Rio row existing.
    nome: Mapped[str] = mapped_column(String(512), nullable=False)
    municipio: Mapped[str | None] = mapped_column(String(128), nullable=True)
    uf: Mapped[str | None] = mapped_column(String(2), nullable=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    objective: Mapped[str] = mapped_column(Text, nullable=False)
    queries: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    search_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # JSONB (like local_businesses): the raw results are meant to be queried later
    # (by url, by publish_date), not only read whole.
    results: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    usage: Mapped[Any] = mapped_column(JSON, nullable=True)
    warnings: Mapped[Any] = mapped_column(JSON, nullable=True)
    usd_cost: Mapped[float] = mapped_column(Numeric(10, 6), nullable=False)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:
        return f"<AtrativoBusca key={self.canonical_key!r} results={len(self.results or [])}>"


# ---------------------------------------------------------------------------
# Image lane — image_lookups / images / entity_images (alembic 0021)
# ---------------------------------------------------------------------------
# Keyed by canonical_key with NO foreign key to rio_records (the AtrativoBusca pattern): the
# archive and its lookups survive a reset-brave-db (REFERENCE_TABLES).


class ImageLookup(Base):
    """One per entity: the image lane's idempotency marker and QID cache.

    outcome: matched | no_match | no_photo | error. ``no_photo`` (a destino with no cover
    yet) and ``error`` are not final — the next run retries.
    via: ibge (destino) | around5km | name30km (atrativo).
    """

    __tablename__ = "image_lookups"

    canonical_key: Mapped[str] = mapped_column(String(256), primary_key=True)
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    uf: Mapped[str | None] = mapped_column(String(2), nullable=True)
    qid: Mapped[str | None] = mapped_column(String(32), nullable=True)
    via: Mapped[str | None] = mapped_column(String(16), nullable=True)
    dist_km: Mapped[float | None] = mapped_column(Float, nullable=True)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Image(Base):
    """One archived file. ``sha1`` is of the bytes actually downloaded (the 1920 px thumb
    or the smaller original); width/height describe those bytes."""

    __tablename__ = "images"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    sha1: Mapped[str] = mapped_column(String(40), nullable=False, unique=True)
    storage_key: Mapped[str] = mapped_column(String(128), nullable=False)
    commons_title: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)  # the Commons file page
    file_url: Mapped[str] = mapped_column(Text, nullable=False)  # the original, no query
    width: Mapped[int] = mapped_column(Integer, nullable=False)
    height: Mapped[int] = mapped_column(Integer, nullable=False)
    mime: Mapped[str] = mapped_column(String(64), nullable=False)
    bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    author: Mapped[str | None] = mapped_column(String(255), nullable=True)
    license: Mapped[str] = mapped_column(String(64), nullable=False)
    license_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    credit_line: Mapped[str] = mapped_column(Text, nullable=False)
    assessment: Mapped[str | None] = mapped_column(String(64), nullable=True)
    commons_status: Mapped[str] = mapped_column(String(16), nullable=False)
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EntityImage(Base):
    """Entity ↔ archived image, plus the push outbox (reviewed_at / pushed_at / push_error).

    role: cover | gallery. rank: 0 = cover, 1.. = gallery order.
    lane: p18 | p180 | p373 | muni_top | atrativo (geo500 only on rows from before 11/2026).
    """

    __tablename__ = "entity_images"
    __table_args__ = (
        UniqueConstraint("canonical_key", "image_id", name="uq_entity_images_key_image"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    canonical_key: Mapped[str] = mapped_column(String(256), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    image_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("images.id"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    rank: Mapped[int] = mapped_column(Integer, nullable=False)
    lane: Mapped[str] = mapped_column(String(16), nullable=False)
    wikidata_qid: Mapped[str | None] = mapped_column(String(32), nullable=True)
    pushed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    push_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # A person (or the review pipeline) confirmed the photo; the outbox sends only these.
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    image: Mapped["Image"] = relationship("Image")


# ---------------------------------------------------------------------------
# Editorial lane — blog columns for attractions and destinations (brave/domains/editorial)
# ---------------------------------------------------------------------------


class EditorialDocument(Base):
    """One blog post. Batch state lives in COLUMNS (as rio_records.descricao_batch_id):
    ``batch_id`` is the claim / Anthropic id, ``extracted_at`` the applied-marker."""

    __tablename__ = "editorial_documents"
    __table_args__ = (
        Index(
            "ix_editorial_documents_batch_id",
            "batch_id",
            postgresql_where=text("batch_id IS NOT NULL"),
        ),
    )

    url: Mapped[str] = mapped_column(String(512), primary_key=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    uf: Mapped[str] = mapped_column(String(2), nullable=False, index=True)
    published_time: Mapped[date | None] = mapped_column(Date, nullable=True)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    body_text: Mapped[str] = mapped_column(Text, nullable=False)
    # [{"name": ..., "lat": ..., "lon": ...}] from the post's Google My Maps KML.
    kml_points: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    # Why a map of the post could not be read (NULL = every map read): the next crawl fetches
    # the KML again even when the text is unchanged — matching depends on it.
    kml_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    batch_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    batch_submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    extracted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The version this row mirrors (body_text / content_hash / published_time above are the
    # current version's, kept here because the extraction reads them): NULL only on a row
    # that no crawl has written yet.
    current_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "editorial_document_versions.id",
            use_alter=True,
            name="fk_editorial_documents_current_version",
        ),
        nullable=True,
    )


class EditorialDocumentVersion(Base):
    """One download of a post whose text differs from the one before: APPEND-ONLY (a version
    is never updated once the next one exists, never deleted). Holds the raw page and the raw
    KML of every map so a re-parse never needs the network. ``modified_time`` is the page's
    ``article:modified_time`` / JSON-LD ``dateModified``: informative only — nearly every post
    carries the same mass-update date, so it is never used to age a fact."""

    __tablename__ = "editorial_document_versions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_url: Mapped[str] = mapped_column(
        String(512), ForeignKey("editorial_documents.url"), nullable=False, index=True
    )
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    html: Mapped[str | None] = mapped_column(Text, nullable=True)  # NULL: backfilled version
    kml_raw: Mapped[dict[str, str]] = mapped_column(JSON, nullable=False, default=dict)  # mid → KML
    body_text: Mapped[str] = mapped_column(Text, nullable=False)
    published_time: Mapped[date | None] = mapped_column(Date, nullable=True)
    modified_time: Mapped[date | None] = mapped_column(Date, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EditorialClaim(Base):
    """One extracted fact: (post, entity, column). ``value`` is always a rewrite; ``evidence``
    is the literal excerpt kept for audit only and NEVER published.

    status: matched | unmatched | ambiguous | held_volatile (volatile columns are stored,
    never pushed) | superseded (a later extraction of the post replaced it) | held_copied (the
    value repeats the post: never pushed) | pending_validation (a perishable fact of a post
    over a year old, waiting for the web check) | outdated / unverified (the check said it is
    out of date / found no evidence: never pushed) | validation_failed (the check kept failing:
    never pushed, not retried by itself). ``unmatched`` is also the state of a fresh
    claim before the resolver ran. Nothing here is ever deleted.
    """

    __tablename__ = "editorial_claims"
    __table_args__ = (Index("ix_editorial_claims_canonical_key", "canonical_key"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # No ON DELETE CASCADE: a claim outlives every other row (retention rule).
    document_url: Mapped[str] = mapped_column(
        String(512), ForeignKey("editorial_documents.url"), nullable=False, index=True
    )
    # The post version the claim was read from; ``superseded_at`` is set (status
    # ``superseded``) when a later extraction replaced it — the row itself stays.
    version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("editorial_document_versions.id", name="fk_editorial_claims_version"),
        nullable=True,
    )
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The status the claim had when it was superseded (matched, outdated, held_copied, …).
    superseded_from_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_kind: Mapped[str] = mapped_column(String(16), nullable=False)  # destino | atrativo
    entity_name: Mapped[str] = mapped_column(String(256), nullable=False)
    municipio_text: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    canonical_key: Mapped[str | None] = mapped_column(String(256), nullable=True)
    match_method: Mapped[str | None] = mapped_column(String(24), nullable=True)
    match_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    field: Mapped[str] = mapped_column(String(48), nullable=False)
    value: Mapped[Any] = mapped_column(JSON, nullable=False)
    stability: Mapped[str] = mapped_column(String(8), nullable=False)  # estavel | volatil
    evidence: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_time: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    # Web check of a perishable fact from an old post (validate.py): the verdict, where it
    # came from and when. Written once per claim; the claim's status moves with it.
    validation_verdict: Mapped[str | None] = mapped_column(String(16), nullable=True)
    validation_sources: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    validation_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Failed web-check attempts (call error, unreadable answer, a fact the model skipped): after
    # ``editorial_validate_max_attempts`` the claim becomes ``validation_failed`` — kept, never
    # sent, not paid for again until an operator reopens it (``brave editorial-retry``).
    validation_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    last_validation_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EditorialDestination(Base):
    """Outbox of the destination editorial columns. Destinations are not in Mar, so this
    table plays the Mar row for them: ``pushed_at`` NULL (and no ``push_error``) = pending;
    ``push_hash`` is the digest of the last payload the API accepted."""

    __tablename__ = "editorial_destinations"

    source_ref: Mapped[str] = mapped_column(String(256), primary_key=True)
    uf: Mapped[str] = mapped_column(String(2), nullable=False, index=True)
    municipio_ibge: Mapped[str] = mapped_column(String(7), nullable=False)
    tourist_name: Mapped[str] = mapped_column(String(256), nullable=False)
    fields: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    push_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pushed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    push_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    @classmethod
    def has_fields(cls) -> Any:
        """SQL: the row still carries at least one column (the resolver empties ``fields`` of a
        row whose claims are no longer matched: it stays, but is never pending nor sent)."""
        return cast(cls.fields, JSONB) != literal_column("'{}'::jsonb")

    @classmethod
    def has_value(cls) -> Any:
        """SQL: at least one column with a value (not only tombstones)."""
        return text(
            "EXISTS (SELECT 1 FROM jsonb_each(CAST(editorial_destinations.fields AS jsonb)) e "
            "WHERE e.value <> 'null'::jsonb)"
        )

    @classmethod
    def has_tombstone(cls) -> Any:
        """SQL: at least one column kept as null (a tombstone the push may clear)."""
        return text(
            "EXISTS (SELECT 1 FROM jsonb_each(CAST(editorial_destinations.fields AS jsonb)) e "
            "WHERE e.value = 'null'::jsonb)"
        )


# ---------------------------------------------------------------------------
# RunHistory — durable engine-sweep run trail (UI-PAINEL-2, Varreduras view)
# ---------------------------------------------------------------------------


class RunHistory(Base):
    """A persisted engine-sweep "run" envelope (the Varreduras DB trail).

    Engine runs lived only in Redis until now (no DB audit trail). This table is
    written at engine-start (status="running") and finalized when the orchestrator
    returns to idle (ended_at, ufs_dispatched, status). synced/failed are NOT
    threaded through the async producer tasks; they are computed ON-READ in the
    list endpoint over the run's [started_at, ended_at] window (RESEARCH #2, A4).

    Mirrors the LLMGeneration table style (mapped_column + server_default).
    """

    __tablename__ = "runs_history"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
    ended_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    ufs: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    depth: Mapped[str] = mapped_column(String(32), nullable=False)
    lane: Mapped[str] = mapped_column(String(32), nullable=False, server_default="both")
    ufs_total: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    ufs_dispatched: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    # Nullable aggregate snapshot — the list endpoint recomputes synced/failed on-read.
    total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    synced: Mapped[int | None] = mapped_column(Integer, nullable=True)
    failed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="running"
    )
    # The operator's per-UF test cap (max_atrativos_per_uf); NULL = uncapped. Written by
    # engine_sweep_run so a reprocess repeats the run's scope instead of a full paid sweep.
    max_per_uf: Mapped[int | None] = mapped_column(Integer, nullable=True)

    def __repr__(self) -> str:
        return (
            f"<RunHistory id={self.id} source={self.source!r} "
            f"depth={self.depth!r} status={self.status!r}>"
        )


# ---------------------------------------------------------------------------
# AuditLog — steward + pipeline action audit trail (D-21, OBS-04)
# ---------------------------------------------------------------------------


class AuditLog(Base):
    """Records steward decisions (approve/reject/reprocess) and pipeline actions.

    Written by the observability.audit module; surfaced via FastAPI /api/v1/audit.
    """

    __tablename__ = "audit_log"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    entity_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    record_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    before_state: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    after_state: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    actor: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:
        return (
            f"<AuditLog id={self.id} action={self.action!r} "
            f"entity_type={self.entity_type!r}>"
        )


# ---------------------------------------------------------------------------
# PoisonQuarantine — Celery poison messages (distinct from reliability DLQ)
# ---------------------------------------------------------------------------


class PoisonQuarantine(Base):
    """Celery tasks that failed permanently after max_retries are quarantined here.

    This is DISTINCT from the reliability review DLQ (routing='dlq' on RioRecord):
      - reliability DLQ = score gate routing; human reviews the territorial record
      - PoisonQuarantine = Celery operational; engineering investigates the failure

    Both must be named and documented clearly to avoid confusion (see PITFALLS §6).
    """

    __tablename__ = "poison_quarantine"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    nascente_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    task_name: Mapped[str] = mapped_column(String(256), nullable=False)
    error_message: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    quarantined_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:
        return (
            f"<PoisonQuarantine id={self.id} task_name={self.task_name!r} "
            f"nascente_id={self.nascente_id}>"
        )


# ---------------------------------------------------------------------------
# RecordEvent — append-only per-record Brave timeline (Log tab)
# ---------------------------------------------------------------------------


class RecordEvent(Base):
    """Append-only per-record event log powering the drawer "Log" tab timeline.

    One row per pipeline stage a record passes through (TripAdvisor synced →
    município resolved → validated → ingested → deduped → scored → routed, or a
    terminal ``quarantined`` on failure). Written by
    ``brave.observability.record_events.record_event`` alongside the existing
    emission points, ALWAYS behind the idempotency early-returns (``store_raw``
    content_hash / ``process_nascente_record`` canonical_key) so a re-sweep of an
    already-ingested record does not re-emit DB-stage events.

    ``source_ref`` is the universal drawer key and exists from the first stage,
    before any Nascente/Rio row (for a TA attraction:
    ``tripadvisor:attraction:{locationId}`` == ``RioRecord.canonical_key``), so a
    ``ibge_unmatched`` failure that returns before ``store_raw`` still has a stable
    identity to group its terminal event under.

    LGPD (T): stores ONLY public-geo + engineering fields — score, routing,
    dlq_reason, IBGE reason, name/uf (public-geo), locationId. NEVER a phone, PII,
    review text, or a username. The ``data`` JSON column carries only those fields.
    """

    __tablename__ = "record_events"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    source_ref: Mapped[str] = mapped_column(String(256), nullable=False)
    entity_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    uf: Mapped[str | None] = mapped_column(String(2), nullable=True)
    nascente_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    rio_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    stage: Mapped[str] = mapped_column(String(48), nullable=False)
    # 'ok' | 'fail' | 'skip'
    status: Mapped[str] = mapped_column(String(8), nullable=False)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    data: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    # clock_timestamp() (not now()): now() returns the TRANSACTION start time, so the
    # ~7 events of one atrativo (all in one per-atrativo commit) would share an identical
    # created_at and the ASC-ordered Log timeline would be ambiguous. clock_timestamp()
    # advances within a txn (real wall-clock) so intra-transaction order is preserved.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()
    )

    def __repr__(self) -> str:
        return (
            f"<RecordEvent id={self.id} stage={self.stage!r} "
            f"status={self.status!r} source_ref={self.source_ref!r}>"
        )


# ---------------------------------------------------------------------------
# RecordEvent indexes — drawer lookup by source_ref + Rio-card lookup by rio_id
# ---------------------------------------------------------------------------
Index(
    "ix_record_events_source_ref",
    RecordEvent.source,
    RecordEvent.source_ref,
)
Index(
    "ix_record_events_rio_id",
    RecordEvent.rio_id,
)
# Retention purge (created_at < cutoff) and the by-source_ref timelines that do not filter
# on `source` (cms / workers drawers) — migration 0016.
Index("ix_record_events_created_at", RecordEvent.created_at)
Index("ix_record_events_ref_created", RecordEvent.source_ref, RecordEvent.created_at)


# ---------------------------------------------------------------------------
# Composite index for territorial-key dedup blocking (D-07)
# ---------------------------------------------------------------------------
Index(
    "ix_rio_territorial_key",
    RioRecord.uf,
    RioRecord.municipio_id,
    RioRecord.entity_type,
)

# Migration 0016 (built CONCURRENTLY there; keep names/columns in step).
Index("ix_rio_records_sub_state", RioRecord.sub_state)
Index("ix_mar_records_rio_id", MarRecord.rio_id)
Index("ix_audit_log_record_id", AuditLog.record_id)
# describe_uf / batch-submit worklist. The CAST is how SQLAlchemy renders
# normalized["descricao_editorial"].as_string() in description_candidates_filter(); without
# it the planner cannot match the predicate (tests/integration/test_migration_0016.py).
Index(
    "ix_rio_description_candidates",
    RioRecord.uf,
    RioRecord.id,
    postgresql_where=text(
        "entity_type = 'attraction' AND descricao_batch_id IS NULL "
        "AND CAST((normalized ->> 'descricao_editorial') AS VARCHAR) IS NULL"
    ),
)


# ---------------------------------------------------------------------------
# ConsentLog — LGPD consent and opt-out log per contact (COMP-01, D-11)
# ---------------------------------------------------------------------------


class ConsentLog(Base):
    """LGPD consent and opt-out log per contact (COMP-01, D-11).

    Separate from audit_log because it serves a different query pattern:
      audit_log   = historical trail (append-only reads)
      consent_log = real-time suppression lookup (is_opted_out check before every send)

    Indexed on phone_e164 for fast suppression lookups.
    FK to rio_records.id enforces that every consent row belongs to a valid atrativo (T-03-01-01).
    """

    __tablename__ = "consent_log"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    phone_e164: Mapped[str] = mapped_column(
        String(32), nullable=False, index=True
    )
    rio_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("rio_records.id"), nullable=False
    )
    legal_basis: Mapped[str] = mapped_column(String(128), nullable=False)
    norteia_identified: Mapped[bool] = mapped_column(Boolean, nullable=False)
    opted_out: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    opted_out_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    opted_out_keyword: Mapped[str | None] = mapped_column(String(32), nullable=True)
    first_contact_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_contact_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    purpose: Mapped[str] = mapped_column(
        String(128), nullable=False, default="business_validation"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    # Relationship to RioRecord (FK: rio_id)
    rio: Mapped["RioRecord"] = relationship("RioRecord", foreign_keys=[rio_id])

    def __repr__(self) -> str:
        return (
            f"<ConsentLog id={self.id} phone_prefix={self.phone_e164[:5]!r} "
            f"opted_out={self.opted_out}>"
        )


# ---------------------------------------------------------------------------
# ConversationMessage — append-only WhatsApp transcript log (DASH-05, R2 Option B)
# ---------------------------------------------------------------------------


def mask_phone(phone: str | None) -> str:
    """Return an LGPD-minimized form of a phone number (R3, T-04-24).

    The conversation transcript MUST NOT persist or surface the raw E.164 number.
    We keep only enough to disambiguate a conversation in the ops UI: the country/
    area prefix and the last two digits, with the middle masked. Empty/None →
    a stable "***" sentinel so the column is never null.

    Examples:
      "+5571999998888" -> "+5571*****88"
      ""               -> "***"
    """
    if not phone:
        return "***"
    digits = phone.strip()
    if len(digits) <= 6:
        # Too short to safely reveal a prefix + suffix — fully mask.
        return "***"
    prefix = digits[:5]
    suffix = digits[-2:]
    return f"{prefix}*****{suffix}"


def whatsapp_candidate_from_phone(phone_raw: str | None) -> str | None:
    """Return a MASKED Brazilian celular (WhatsApp candidate) or None (LGPD, Phase F).

    Phase F enrichment captures a `whatsapp_candidate` (celular + DDD) from the
    phone surfaced by an enrichment source (Google Places `internationalPhoneNumber`).
    Only a MOBILE line (celular) is a plausible WhatsApp number, so landlines are
    rejected. The returned value is ALWAYS the ``mask_phone()`` form — the raw celular
    is NEVER returned, so callers can store it in ``normalized["contact"]
    ["whatsapp_candidate"]`` and surface it on the board without leaking PII (R3).

    Celular shape (Brazil): DDD(2) + leading 9 + 8 subscriber digits = 11 national
    digits with the subscriber part starting in ``9`` (Google exposes no mobile/landline
    flag nor a DDD field — the DDD is embedded and parsed from the number).

    Args:
        phone_raw: Raw phone string from an enrichment source (E.164, ``55``-prefixed,
            or bare national). None/empty/landline/non-celular → None.

    Returns:
        Masked celular (e.g. ``"+5573*****01"``) or None when not a BR celular.
    """
    if not phone_raw:
        return None

    digits = "".join(c for c in phone_raw if c.isdigit())
    if not digits:
        return None

    # Derive the national number (DDD + subscriber), stripping a +55 country code.
    if len(digits) in (12, 13) and digits.startswith("55"):
        national = digits[2:]
    elif len(digits) in (10, 11):
        national = digits
    else:
        return None

    # Celular = 11 national digits with the subscriber part starting in 9
    # (DDD(2) + 9 + 8). A 10-digit national number is a landline → rejected.
    if len(national) != 11 or national[2] != "9":
        return None

    return mask_phone(f"+55{national}")


class ConversationMessage(Base):
    """Append-only log of every WhatsApp conversation message boundary (R2 Option B).

    Written by the outreach/resume Celery tasks at every message boundary so the
    dashboard transcript read endpoint is a trivial `SELECT ... ORDER BY created_at`,
    decoupled from LangGraph's internal checkpoint serialization (RESEARCH §4).

    Posture mirrors ConsentLog: our-own-table, FK rio_id → rio_records, LGPD-minimized.
    UNLIKE ConsentLog (which indexes the raw phone_e164 for suppression lookups), this
    table stores ONLY a masked phone (R3) — the raw E.164 number is NEVER persisted here,
    so transcripts cannot leak PII (T-04-24).

    Append-only by contract (T-04-26): there is no update or delete path. Rows are
    written on the task's own committed session, never orphaned/uncommitted.

    Idempotency by identity (CR-03): each row carries a deterministic `turn_seq`
    (0-based chronological position in the thread). A UNIQUE (rio_id, turn_seq)
    constraint backstops the append-only "no duplicate" contract — a retried/
    replayed task inserts the same (rio_id, turn_seq) and the writer's existence
    check (or ON CONFLICT DO NOTHING) makes the re-run a true no-op, regardless of
    any drift between the persisted-row count and the graph's `messages` length.
    """

    __tablename__ = "conversation_message"
    __table_args__ = (
        # CR-03: idempotency by identity — a replayed turn cannot duplicate.
        UniqueConstraint("rio_id", "turn_seq", name="uq_conversation_message_rio_turn"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rio_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("rio_records.id"), nullable=False, index=True
    )
    # CR-03: 0-based chronological position of this message in the rio's thread.
    # Unique per (rio_id, turn_seq) — the append-only idempotency key.
    turn_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    # LGPD-minimized phone only — NEVER the raw phone_e164 (R3, T-04-24).
    phone_masked: Mapped[str] = mapped_column(String(32), nullable=False)
    # "outbound" (Norteia → owner) | "inbound" (owner → Norteia)
    direction: Mapped[str] = mapped_column(String(16), nullable=False)
    # LangGraph turn role: "assistant" | "user" (mirrors messages[].role)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    # DeepSeek extraction snapshot at this boundary (nullable; resume follow-ups only)
    extracted: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    # Relationship to RioRecord (FK: rio_id)
    rio: Mapped["RioRecord"] = relationship("RioRecord", foreign_keys=[rio_id])

    def __repr__(self) -> str:
        return (
            f"<ConversationMessage id={self.id} rio_id={self.rio_id} "
            f"direction={self.direction!r} role={self.role!r}>"
        )


# ---------------------------------------------------------------------------
# ConfigSetting — operator-tunable runtime config overlay (Phase D)
# ---------------------------------------------------------------------------


class ConfigSetting(Base):
    """Sparse key→value overlay for operator-tunable runtime config (Phase D).

    Each row is one dotted config key (e.g. "score.threshold_mar",
    "source.tripadvisor.enabled", "engine.mode") whose value is wrapped as
    ``{"v": <any>}`` so any JSON scalar/list/dict — including ``None``, ``False``,
    or ``0`` — round-trips through the JSON column unambiguously (row presence,
    not a NULL, marks "set"). brave.config.runtime.load_effective_config reads
    every row and overlays it onto the env-bootstrapped AppConfig.

    ABSENT rows → the effective config equals the env/AppConfig defaults
    (behavior-neutral). The idempotent seed (runtime.seed_default_config) inserts
    default rows equal to the current env-effective values, so a freshly seeded
    base behaves identically to one with no rows at all.

    This is the FIRST table in the repo to carry an ``updated_at`` column with an
    ``onupdate`` bump. NB: ``onupdate=func.now()`` is an ORM-flush-level hook
    (fires on SQLAlchemy ORM UPDATE), NOT a DB trigger — a raw SQL UPDATE will not
    bump it. The Alembic DDL therefore only emits the INSERT-time ``server_default``.
    """

    __tablename__ = "config_settings"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    # Always the {"v": <any>} wrapper — never NULL (see class docstring).
    value: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    updated_by: Mapped[str | None] = mapped_column(String, nullable=True)

    def __repr__(self) -> str:
        return f"<ConfigSetting key={self.key!r}>"


# ---------------------------------------------------------------------------
# Reference tables — static carga-inicial territorial base (seeded, not pipeline)
# ---------------------------------------------------------------------------
#
# These three tables replace the mtur destino-seed lane: the collection lanes read
# their parent destinos / geo resolution from here instead of running static CSV
# data through the whole Brave pipeline. They are seeded at migrate time by
# scripts/seed_reference_data.py and are PRESERVED across a reset-brave-db wipe
# (they carry no pipeline state and nothing FK-references them).
#
# Column types are chosen so the resolver dataclasses IbgeMunicipio
# (brave/domains/tripadvisor/ibge.py) and IbgeDistrito (brave/shared/ibge_distritos.py)
# round-trip unchanged.


class Municipio(Base):
    """IBGE municipality reference row + folded-in mtur turistic categorization.

    Loaded from data/ibge/ibge_municipios.csv (5571 rows). The nullable
    ``categoria`` / ``regiao_turistica`` columns carry the mtur turistic signal
    folded in from data/mtur/municipios_mtur_2025.csv — only ~2922/5571 rows have
    them, so both are nullable.
    """

    __tablename__ = "municipios"

    ibge_code: Mapped[str] = mapped_column(String(7), primary_key=True)
    nome: Mapped[str] = mapped_column(String(128), nullable=False)
    uf: Mapped[str] = mapped_column(String(2), nullable=False, index=True)
    lat: Mapped[float] = mapped_column(Float, nullable=False)
    lng: Mapped[float] = mapped_column(Float, nullable=False)
    # mtur fold-in — nullable (only ~2922/5571 rows carry a turistic categorization).
    categoria: Mapped[str | None] = mapped_column(String(32), nullable=True)
    regiao_turistica: Mapped[str | None] = mapped_column(String(128), nullable=True)

    def __repr__(self) -> str:
        return (
            f"<Municipio ibge_code={self.ibge_code!r} nome={self.nome!r} "
            f"uf={self.uf!r}>"
        )


class Distrito(Base):
    """IBGE distrito reference row (DTB — Divisão Territorial Brasileira).

    Loaded from data/ibge/ibge_distritos.csv (10751 rows). No GPS — distritos are
    resolved by name only, scoped to the parent município via ``ibge_code``.
    """

    __tablename__ = "distritos"

    distrito_code: Mapped[str] = mapped_column(String(9), primary_key=True)
    nome: Mapped[str] = mapped_column(String(128), nullable=False)
    ibge_code: Mapped[str] = mapped_column(String(7), nullable=False, index=True)
    municipio_nome: Mapped[str] = mapped_column(String(128), nullable=False)
    uf: Mapped[str] = mapped_column(String(2), nullable=False)

    def __repr__(self) -> str:
        return (
            f"<Distrito distrito_code={self.distrito_code!r} nome={self.nome!r} "
            f"ibge_code={self.ibge_code!r}>"
        )


class UfGeoid(Base):
    """TripAdvisor UF → geoId reference row.

    Loaded from data/tripadvisor/uf_geoids.json (27 rows). The DB fallback for
    resolve_geo_id reads this table on a Redis miss.
    """

    __tablename__ = "uf_geoids"

    uf: Mapped[str] = mapped_column(String(2), primary_key=True)
    geo_id: Mapped[int] = mapped_column(Integer, nullable=False)

    def __repr__(self) -> str:
        return f"<UfGeoid uf={self.uf!r} geo_id={self.geo_id}>"


class LocalBusiness(Base):
    """Cadastur tourism-service provider (MTur) — reference row, not pipeline output.

    Loaded from the 12 MTur "Prestadores de Serviços Turísticos" datasets
    (``cadastur-01`` … ``cadastur-12`` on dados.gov.br) by
    ``scripts/cadastur_import.py``. One resource per quarter since ~2006; the import
    reads only the most recent.

    WHY a reference table and not a Brave lane: Cadastur is a static quarterly
    register with an official issuer and a natural key. Running it through
    Nascente → Rio → Mar would score and dedup data that needs neither — the same
    reasoning that retired the Mtur destino-seed lane (see the module docstring of
    scripts/seed_reference_data.py).

    Column names deliberately mirror ``local_businesses`` in norteia-api
    (2026_03_11_105843_create_local_businesses_table.php) so a future push maps 1:1.
    Not mirrored, because Cadastur carries neither: ``latitude``/``longitude`` and
    ``destination_id``. The register has only a textual address, so those need a
    geocoding pass that is deliberately out of scope here.

    LGPD: the importer reads a fixed ALLOW-LIST of columns (see
    ``scripts/cadastur_import.py``). "Guias de Turismo" ships CPF, birth date, blood
    type and ID-document number in the same sheet; an allow-list keeps a future MTur
    column addition from leaking them, which a deny-list would not.
    """

    __tablename__ = "local_businesses"

    # COMPOSITE key: (cadastur_dataset, cadastur). Measured, not assumed — 3 CNPJs are
    # registered in BOTH cadastur-05 and cadastur-08, and across all 12 datasets the
    # overlap is routine (an agency that also operates transport). Keying on the
    # certificate alone made one category silently overwrite the other.
    #
    # "Número do Certificado" is MTur's own registration number — in practice the CNPJ
    # digits for legal entities. Stable across quarters and present in all 12 datasets
    # including Guias de Turismo, which is why it is the key and `cnpj` is not.
    cadastur: Mapped[str] = mapped_column(String(64), primary_key=True)
    # Which of the 12 datasets this row came from ("cadastur-04").
    cadastur_dataset: Mapped[str] = mapped_column(String(16), primary_key=True)
    # One of the 8 values of norteia-api's local_businesses.business_type enum.
    business_type: Mapped[str] = mapped_column(String(32), nullable=False)

    trade_name: Mapped[str] = mapped_column(String(300), nullable=False)
    company_name: Mapped[str | None] = mapped_column(String(300), nullable=True)
    cnpj: Mapped[str | None] = mapped_column(String(18), nullable=True, index=True)
    legal_type: Mapped[str | None] = mapped_column(String(120), nullable=True)

    uf: Mapped[str | None] = mapped_column(String(2), nullable=True, index=True)
    municipio: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Resolved against the `municipios` reference table by (nome, uf); NULL when the
    # name is ambiguous or absent. No fuzzy matching — a wrong IBGE code is worse
    # than none.
    municipio_ibge: Mapped[str | None] = mapped_column(String(7), nullable=True, index=True)
    address: Mapped[str | None] = mapped_column(Text, nullable=True)

    phone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    email: Mapped[str | None] = mapped_column(String(256), nullable=True)
    website: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # Pipe-separated in the source ("| Português | Inglês") → list[str].
    languages: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    # "Validade do Certificado", an Excel serial in the sheet → ISO date string. The
    # register's only per-row freshness signal. Stored, never used as a drop filter:
    # MTur leaves stale validity dates on rows that are otherwise Regular/Operação,
    # so filtering on it would silently delete live providers.
    certificate_valid_until: Mapped[str | None] = mapped_column(String(10), nullable=True)

    # Type-specific columns kept as-is: UHs/Leitos Acessíveis for hospedagem, área e
    # ambientação for parques temáticos, etc. A JSON blob rather than 40 sparse
    # columns — 12 datasets with different sheets, one table.
    extra: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    # The resource TITLE the row came from — "Meios de Hospedagem - 2º Trimestre/2026",
    # 38 chars on the real files. The register has no per-row timestamp, so this is the
    # provenance of which quarterly file a row was read from.
    source_quarter: Mapped[str | None] = mapped_column(String(128), nullable=True)
    imported_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:
        return (
            f"<LocalBusiness cadastur={self.cadastur!r} "
            f"trade_name={self.trade_name!r} uf={self.uf!r}>"
        )
