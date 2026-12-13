"""DLQ management endpoints (D-21, CORE-07, CORE-08, D-07, D-08, Phase F).

GET  /api/v1/dlq                          — list DLQ records
PATCH /api/v1/dlq/{rio_id}/reprocess      — trigger reprocess
PATCH /api/v1/dlq/{rio_id}/descarte       — steward reject
PATCH /api/v1/dlq/{rio_id}/validate       — steward validate: set validacao_humana=100 → re-score → Mar + push (D-07)
PATCH /api/v1/dlq/{rio_id}/aceitar-place  — steward accepts a business-typed Google match as the place
PATCH /api/v1/dlq/{rio_id}/liberar-google — steward drops a review verdict (Google homonym, unconfirmed category)
PATCH /api/v1/dlq/{rio_id}/aceitar-nome   — steward accepts an English-termed name as is (nome_em_ingles)
POST  /api/v1/dlq/validate-batch          — batch validate all DLQ records for a UF (D-08)
POST  /api/v1/dlq/whatsapp-batch          — manual DLQ→WhatsApp move for atrativos (Phase F)
"""

import hmac
import uuid
from collections.abc import Callable
from typing import Any

import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from brave.api.deps import (
    get_db,
    get_publish_enqueue,
    get_steward_config,
    require_editing_unlocked,
    require_steward_or_bearer,
)
from brave.config.runtime import load_effective_config
from brave.config.settings import StewardConfig
from brave.core.atrativos.state_machine import advance_sub_state
from brave.core.mar.publication import promote
from brave.core.mar.service import NOME_ACEITO_KEY, NOME_EM_INGLES_REASON, has_active_mar
from brave.core.models import AuditLog, RioRecord
from brave.core.repositories import SqlAlchemyDlqRepository
from brave.core.rio.persist import persist_normalized
from brave.core.rio.routing import route_by_score
from brave.domains.places.places_enrichment import (
    CATEGORIA_LIBERADA_KEY,
    CATEGORIA_REVISAO_REASON,
    GOOGLE_TIPO_ACEITO_KEY,
    GOOGLE_TIPO_NEGOCIO_REASON,
    STEWARD_REVIEW_REASONS,
    is_mall_match,
)
from brave.observability.audit import write_audit

router = APIRouter()
logger = structlog.get_logger(__name__)

# Stateless data-access seam (Phase A). The Session is passed per call and the
# endpoint still owns the transaction — this repo only reads.
_dlq_repo = SqlAlchemyDlqRepository()


def require_steward(
    x_steward_secret: str | None = Header(None, alias="X-Steward-Secret"),
    steward_config: StewardConfig = Depends(get_steward_config),
) -> None:
    """Authenticate a steward on the mutating DLQ endpoints (T-02-06-01 / CR-01).

    These endpoints set validacao_humana=100, re-score into Mar, and push to the
    production norteia-api — a write-to-production trust boundary. Mirrors the
    webhook auth pattern: constant-time hmac compare, fail-closed (an unset
    BRAVE_STEWARD_SECRET rejects every caller), 401 before any DB work, secret
    never logged. Phase 4 (DASH-06) supersedes this with dashboard Bearer auth.
    """
    expected = steward_config.secret
    if not x_steward_secret or not expected:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="X-Steward-Secret header required",
        )
    if not hmac.compare_digest(x_steward_secret, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid X-Steward-Secret",
        )


# ---------------------------------------------------------------------------
# Phase F — manual DLQ→WhatsApp move (atrativos): body + eligibility + dispatch
# ---------------------------------------------------------------------------


class WhatsAppBatchBody(BaseModel):
    """Request body for POST /api/v1/dlq/whatsapp-batch.

    rio_ids are atrativo RioRecord UUIDs currently in DLQ (routing="dlq", sub_state
    None) to move into the WhatsApp column. min_length=1 → an empty list is a 422.
    """

    rio_ids: list[uuid.UUID] = Field(
        ...,
        min_length=1,
        description="Atrativo rio_ids currently in DLQ to move to the WhatsApp column.",
    )


def _is_whatsapp_eligible(normalized: dict | None) -> bool:
    """Eligible for the manual WhatsApp move iff the atrativo has NO horário AND NO preço.

    Server-side eligibility gate (Phase F): a WhatsApp owner-consultation only makes
    sense when we are still MISSING opening hours and price. A record that already
    carries either is rejected (422) — there is nothing to ask the owner.

    Horário sources:
      - normalized["weekday_text"]   (list[str]) — Google Places opening hours (SignalAgent)
      - normalized["owner_horarios"] (str)       — owner-confirmed schedule (post-outreach)
    Preço source:
      - normalized["owner_valor"]    (str)       — owner-confirmed price (the only price a
        pre-outreach atrativo can carry; Places exposes no price today)

    normalized may be None → treated as no horário / no preço → eligible.
    """
    n = normalized or {}
    has_horario = bool(n.get("weekday_text")) or bool(n.get("owner_horarios"))
    has_preco = bool(n.get("owner_valor"))
    return not has_horario and not has_preco


def _dispatch_or_inline(task, *args) -> None:
    """Dispatch a Celery task with an inline-.run fallback (dispatch-then-inline-fallback).

    Same idiom used elsewhere (reprocess endpoint above, the atrativos FSM chain):
    .delay() on a live broker; on any dispatch error (no broker in tests/dev, or a
    real broker-down) run the task body inline in-process. Callers commit the record
    BEFORE calling this (WR-01) so the inline .run's own session sees the committed
    state and can re-acquire the released row lock. An inline failure is logged, never
    raised — the record move is already committed and the send/discovery is retryable.
    """
    try:
        task.delay(*args)
    except Exception:
        try:
            task.run(*args)
        except Exception as exc:  # noqa: BLE001 — move committed; work retryable
            logger.warning(
                "dlq_whatsapp_dispatch_inline_failed",
                task=getattr(task, "name", str(task)),
                error=str(exc),
            )


@router.get("/api/v1/dlq")
def list_dlq(
    uf: str | None = Query(None),
    entity_type: str | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
) -> list[dict]:
    """List DLQ records (routing='dlq').

    Optional filters: uf, entity_type.
    Default limit: 50.
    """
    rows = _dlq_repo.list_dlq(db, uf=uf, entity_type=entity_type, limit=limit)
    return [
        {
            "id": str(r.id),
            "nascente_id": str(r.nascente_id),
            "entity_type": r.entity_type,
            "uf": r.uf,
            # público-geo identity so the DLQ/Revisão table names the failing record
            # instead of showing only "destination"/"attraction" (LGPD: name +
            # município are public-geo, never PII).
            "name": (r.normalized or {}).get("name"),
            "municipio": (r.normalized or {}).get("municipio"),
            "routing": r.routing,
            "dlq_reason": r.dlq_reason,
            "score": float(r.score) if r.score is not None else None,
            "score_version": r.score_version,
            "canonical_key": r.canonical_key,
        }
        for r in rows
    ]


@router.patch(
    "/api/v1/dlq/{rio_id}/reprocess",
    status_code=202,
    dependencies=[Depends(require_steward_or_bearer)],
)
def reprocess_dlq_record(
    rio_id: uuid.UUID,
    db: Session = Depends(get_db),
) -> dict:
    """Trigger reprocessing of a DLQ record.

    Dispatches reprocess_record_task via Celery.
    Returns 202 Accepted.
    """
    rio = db.get(RioRecord, rio_id)
    if rio is None:
        raise HTTPException(status_code=404, detail="RioRecord not found")

    # Dispatch Celery task
    try:
        from brave.tasks.pipeline import reprocess_record_task

        reprocess_record_task.delay(str(rio_id))
    except Exception:
        # In tests/dev without Celery broker, fall back to synchronous reprocess
        from brave.config.runtime import load_effective_config
        from brave.core.rio.routing import reprocess_record

        reprocess_record(db, rio_id, load_effective_config(db).score)

    write_audit(
        session=db,
        action="dlq_reprocessed",
        entity_type=rio.entity_type,
        record_id=rio.id,
        before_state={"routing": "dlq", "dlq_reason": rio.dlq_reason},
        actor="steward",
    )
    return {"status": "accepted", "rio_id": str(rio_id)}


@router.patch(
    "/api/v1/dlq/{rio_id}/validate",
    status_code=202,
    dependencies=[Depends(require_steward_or_bearer)],
)
def validate_dlq_record(
    rio_id: uuid.UUID,
    db: Session = Depends(get_db),
    enqueue: Callable[[str], Any] = Depends(get_publish_enqueue),
) -> dict:
    """Steward validates a DLQ record: validacao_humana=100 → re-score → Mar + publish (D-07).

    The validation waives the recency rule on the record for good (#188); the batch
    validate below does not, so a UF-wide click never publishes stale places en masse.

    promote() audits (dlq_validated), commits, then enqueues brave.publish_mar. A broker
    outage never fails the request: push_queued=False and the row stays pending.

    Returns 202 with {status, rio_id, routing, push_queued}.
    """
    rio = db.get(RioRecord, rio_id)
    if rio is None:
        raise HTTPException(status_code=404, detail="RioRecord not found")

    p = promote(db, rio, actor="steward", enqueue=enqueue, waive_recency=True)
    return {
        "status": "accepted",
        "rio_id": str(rio_id),
        "routing": p.routing,
        "push_queued": p.push_queued,
    }


@router.patch(
    "/api/v1/dlq/{rio_id}/aceitar-place",
    status_code=202,
    dependencies=[Depends(require_steward_or_bearer)],
)
def accept_place_dlq_record(
    rio_id: uuid.UUID,
    db: Session = Depends(get_db),
) -> dict:
    """Steward confirms the business-typed Google match IS the atrativo (google_tipo_negocio).

    Google files some places under a business type (Cachoeira Paracupeba as a restaurant),
    so the Places gate dropped the id and all its data. This restores the id from the
    places_hard_descarte audit, marks it accepted and re-runs the enrichment: one Place
    Details call (no Text Search), the gate lets THIS id through, the record is re-scored.
    Only for a match whose place_name the steward checked — a different establishment
    (a homonym school) needs a descarte, not this.

    422 when the record is not an atrativo in DLQ or never had a google_tipo_negocio match,
    and when the match is a mall: the gate never lets a mall through, so the call would pay a
    Place Details and park the record again (Mercado Público de Florianópolis under hybrid) —
    the steward releases it with liberar-google instead.
    """
    rio = db.get(RioRecord, rio_id, with_for_update=True)
    if rio is None:
        raise HTTPException(status_code=404, detail="RioRecord not found")
    if rio.entity_type != "attraction" or rio.routing != "dlq":
        raise HTTPException(status_code=422, detail="not_attraction_in_dlq")
    audits = db.scalars(
        select(AuditLog)
        .where(AuditLog.record_id == rio.id, AuditLog.action == "places_hard_descarte")
        .order_by(AuditLog.created_at.desc())
    ).all()
    match = next(
        (
            a.after_state
            for a in audits
            if (a.after_state or {}).get("reason") == GOOGLE_TIPO_NEGOCIO_REASON
            and (a.after_state or {}).get("place_id")
        ),
        None,
    )
    if match is None:
        raise HTTPException(status_code=422, detail="no_google_tipo_negocio_match")
    if "types" in match:  # the match's own Details types
        primary, types = match.get("primary_type"), match["types"]
    else:  # older audit rows: the record's last Details (stale if re-enriched since)
        stored = rio.normalized or {}
        primary = match.get("primary_type") or stored.get("google_primary_type")
        types = stored.get("google_types")
    if is_mall_match(primary, types):
        raise HTTPException(status_code=422, detail="mall_never_accepted: use liberar-google")
    place_id = match["place_id"]

    before_state = {"routing": rio.routing, "dlq_reason": rio.dlq_reason}
    normalized = dict(rio.normalized or {})
    persist_normalized(
        db,
        rio,
        normalized,
        # google_enriched=False re-opens the paid sub-step; place_id_cache skips the search.
        {**normalized, "place_id_cache": place_id, GOOGLE_TIPO_ACEITO_KEY: place_id,
         "google_enriched": False},
    )
    if rio.dlq_reason == GOOGLE_TIPO_NEGOCIO_REASON:
        rio.dlq_reason = None  # sticky: the re-score would keep the record parked on it
    write_audit(
        session=db,
        action="dlq_place_accepted",
        entity_type=rio.entity_type,
        record_id=rio.id,
        before_state=before_state,
        after_state={
            "place_id": place_id,
            "place_name": match.get("place_name"),
            "primary_type": match.get("primary_type"),
        },
        actor="steward",
    )
    db.commit()  # WR-01: commit before dispatch (the task re-locks the row)

    from brave.tasks.pipeline import enrich_places_task

    _dispatch_or_inline(enrich_places_task, str(rio_id))
    return {
        "status": "accepted",
        "rio_id": str(rio_id),
        "place_id": place_id,
        "place_name": match.get("place_name"),
    }


@router.patch(
    "/api/v1/dlq/{rio_id}/liberar-google",
    status_code=200,
    dependencies=[Depends(require_steward_or_bearer)],
)
def release_google_dlq_record(
    rio_id: uuid.UUID,
    db: Session = Depends(get_db),
) -> dict:
    """Steward drops a review verdict on a record parked for it (STEWARD_REVIEW_REASONS).

    For a match that is a homonym or a wrong listing (Praia de Parajuru → a closed resort):
    the atrativo is real, Google's data is not its own. The place_id was already cleared by
    the Places gate, so nothing of Google's is kept; the record is re-scored on its own
    signals and goes on like any other (description, promote). No Places call.

    For categoria_revisao (Mercado Municipal under "Lojas", no place type on Google): the
    steward says it IS an atrativo; the mark keeps the category gate from parking it again.

    422 when the record is not in DLQ on one of those reasons.
    """
    rio = db.get(RioRecord, rio_id, with_for_update=True)
    if rio is None:
        raise HTTPException(status_code=404, detail="RioRecord not found")
    if rio.routing != "dlq" or rio.dlq_reason not in STEWARD_REVIEW_REASONS:
        raise HTTPException(status_code=422, detail="not_in_google_review")

    before_state = {"routing": rio.routing, "dlq_reason": rio.dlq_reason}
    categoria = rio.dlq_reason == CATEGORIA_REVISAO_REASON
    # Every release says it IS an atrativo: a market under "Lojas" released from
    # google_tipo_negocio would otherwise sit behind the category gate with no description.
    normalized = dict(rio.normalized or {})
    persist_normalized(db, rio, normalized, {**normalized, CATEGORIA_LIBERADA_KEY: True})
    rio.dlq_reason = None  # sticky: the re-score would keep it otherwise
    route_by_score(db, rio, load_effective_config(db).score)
    after_state = {"routing": rio.routing, "dlq_reason": rio.dlq_reason}
    write_audit(
        session=db,
        action="dlq_categoria_released" if categoria else "dlq_google_released",
        entity_type=rio.entity_type,
        record_id=rio.id,
        before_state=before_state,
        after_state=after_state,
        actor="steward",
    )
    db.commit()
    return {"status": "ok", "rio_id": str(rio_id), **after_state}


@router.patch(
    "/api/v1/dlq/{rio_id}/aceitar-nome",
    status_code=200,
    dependencies=[Depends(require_steward_or_bearer)],
)
def accept_name_dlq_record(
    rio_id: uuid.UUID,
    db: Session = Depends(get_db),
    enqueue: Callable[[str], Any] = Depends(get_publish_enqueue),
) -> dict:
    """Steward accepts the name of a record held as nome_em_ingles ("Beach Park") (AJ-17).

    The acceptance is stored for that exact name and the record is re-scored. ``in_mar`` says
    it has an active Mar row; only then, and back on routing "mar", is its publish enqueued
    (a record that never reached Mar enters by the normal promotion).

    422 when the record is not in DLQ on nome_em_ingles.
    """
    rio = db.get(RioRecord, rio_id, with_for_update=True)
    if rio is None:
        raise HTTPException(status_code=404, detail="RioRecord not found")
    if rio.routing != "dlq" or rio.dlq_reason != NOME_EM_INGLES_REASON:
        raise HTTPException(status_code=422, detail="not_in_name_review")

    before_state = {"routing": rio.routing, "dlq_reason": rio.dlq_reason}
    normalized = dict(rio.normalized or {})
    name = normalized.get("name")
    persist_normalized(db, rio, normalized, {**normalized, NOME_ACEITO_KEY: name})
    route_by_score(db, rio, load_effective_config(db).score)
    after_state = {"routing": rio.routing, "dlq_reason": rio.dlq_reason}
    write_audit(
        session=db,
        action="dlq_name_accepted",
        entity_type=rio.entity_type,
        record_id=rio.id,
        before_state=before_state,
        after_state={**after_state, NOME_ACEITO_KEY: name},
        actor="steward",
    )
    in_mar = has_active_mar(db, rio.id)
    publish = in_mar and after_state["routing"] == "mar"
    db.commit()

    push_queued = False
    if publish:
        try:
            enqueue(str(rio_id))
            push_queued = True
        except Exception as exc:  # noqa: BLE001 — broker down: the outbox recovers it
            logger.error("publish_enqueue_failed", rio_id=str(rio_id), error=str(exc))
    return {
        "status": "ok",
        "rio_id": str(rio_id),
        **after_state,
        "in_mar": in_mar,
        "push_queued": push_queued,
    }


@router.post(
    "/api/v1/dlq/validate-batch",
    status_code=202,
    dependencies=[Depends(require_steward_or_bearer)],
)
def validate_batch(
    uf: str = Query(..., description="Two-letter UF code (e.g. 'BA')"),
    entity_type: str = Query("destination"),
    limit: int = Query(100, ge=1, le=1000),
    db: Session = Depends(get_db),
    enqueue: Callable[[str], Any] = Depends(get_publish_enqueue),
) -> dict:
    """Batch validate all DLQ records for a UF (D-08, T-02-06-02, T-02-06-03).

    Runs promote() on every DLQ record matching uf + entity_type, up to limit — one
    audit row + commit per record, then the publish enqueue. A broker outage leaves
    rows pending (the outbox recovers them); the loop always finishes.

    Security: uf is required (no wildcard). limit is capped at 1000 (T-02-06-03).

    Returns 202 with {status, uf, validated}.
    """
    rows = _dlq_repo.list_dlq(db, uf=uf, entity_type=entity_type, limit=limit)

    validated = 0
    for rio in rows:
        promote(db, rio, actor="steward", enqueue=enqueue)
        validated += 1

    return {"status": "accepted", "uf": uf, "validated": validated}


@router.post(
    "/api/v1/dlq/whatsapp-batch",
    status_code=202,
    dependencies=[
        Depends(require_steward_or_bearer),
        Depends(require_editing_unlocked),
    ],
)
def dlq_to_whatsapp_batch(
    body: WhatsAppBatchBody,
    db: Session = Depends(get_db),
) -> dict:
    """Manually move DLQ atrativos into the WhatsApp column (Phase F — the single entry).

    This REPLACES the old auto-gate approve/reject flow as the operator's way to send an
    atrativo to WhatsApp outreach. It accepts a list of atrativo rio_ids currently in DLQ
    and, for each ELIGIBLE record, moves it to sub_state="aguardando_consulta_whatsapp"
    (off the DLQ column, routing="in_progress") and branches:

      - has a captured celular (normalized["contact"]["whatsapp_candidate"] present) →
        advance aguardando_consulta_whatsapp → whatsapp_in_progress and dispatch
        outreach_task (the existing LangGraph consent/ramp/quality/Twilio path).
      - no celular → dispatch discover_whatsapp_number_task (LLM number-discovery): on a
        found number it proceeds to outreach; offline / not-found it bounces the record
        back to DLQ with dlq_reason="no_contact_found".

    ELIGIBILITY (server-side, 422): only atrativos with NO horário AND NO preço qualify —
    a record that already has weekday_text / owner_horarios / owner_valor has nothing to
    ask the owner. The batch is ATOMIC: if ANY id is ineligible or invalid (not found /
    not an attraction / not in DLQ / already in WhatsApp), the whole request returns 422
    with a per-item breakdown and NOTHING is moved.

    Auth: require_steward_or_bearer (mutation) THEN require_editing_unlocked (Motor
    Pausado edit-lock, Phase C) — auth-before-lock, so an unauthenticated caller gets 401,
    never a 423 that would leak lock state. While the engine is LIGADO this returns 423.

    WR-01: each eligible record's move + audit is committed BEFORE its Celery dispatch, so
    a broker-down / inline fallback sees the committed state and the released row lock. The
    dispatch uses the dispatch-then-inline-fallback idiom.

    Returns 202 with {status, moved, outreach, discovery}.
    """
    # Pass 1 — validate every id up front (no mutation). Atomic: any failure → 422.
    to_move_ids: list[uuid.UUID] = []
    ineligible: list[dict] = []
    for rid in body.rio_ids:
        rio = db.get(RioRecord, rid)
        reason: str | None = None
        if rio is None:
            reason = "not_found"
        elif rio.entity_type != "attraction":
            reason = "not_attraction"
        elif rio.routing != "dlq":
            reason = "not_in_dlq"
        elif rio.sub_state is not None:
            reason = "already_in_whatsapp"
        elif not _is_whatsapp_eligible(rio.normalized):
            reason = "has_horario_or_preco"

        if reason is not None:
            ineligible.append({"rio_id": str(rid), "reason": reason})
        else:
            to_move_ids.append(rid)

    if ineligible:
        # Atomic — one bad id fails the whole batch; nothing has been mutated yet.
        raise HTTPException(
            status_code=422,
            detail={"error": "ineligible_records", "ineligible": ineligible},
        )

    # Pass 2 — move each eligible record under a fresh row lock, commit, then dispatch.
    outreach = 0
    discovery = 0
    for rid in to_move_ids:
        # CR-04: re-lock per record (the first commit below releases prior locks).
        rio = db.get(RioRecord, rid, with_for_update=True)
        if rio is None or rio.routing != "dlq" or rio.sub_state is not None:
            # Raced away between validation and move — skip defensively (no partial move).
            continue

        # dlq → aguardando_consulta_whatsapp (audited FSM edge; routing set separately).
        advance_sub_state(
            db, rio, None, "aguardando_consulta_whatsapp",
            actor="steward", validate=True, lock=False,
        )
        # Move OFF the DLQ column while the WhatsApp consultation is in flight.
        rio.routing = "in_progress"

        candidate = ((rio.normalized or {}).get("contact") or {}).get("whatsapp_candidate")
        branch = "outreach" if candidate else "discovery"

        if candidate:
            # Have a WhatsApp number → approve for outreach immediately.
            advance_sub_state(
                db, rio, "aguardando_consulta_whatsapp", "whatsapp_in_progress",
                actor="steward", validate=True, lock=False,
            )

        write_audit(
            session=db,
            action="dlq_to_whatsapp",
            entity_type=rio.entity_type,
            record_id=rio.id,
            before_state={"routing": "dlq", "sub_state": None},
            after_state={"routing": rio.routing, "sub_state": rio.sub_state, "branch": branch},
            actor="steward",
        )

        # WR-01: commit the move BEFORE dispatch (releases the row lock; the worker /
        # inline .run sees the committed state).
        db.commit()

        if candidate:
            from brave.tasks.pipeline import outreach_task

            _dispatch_or_inline(outreach_task, str(rid))
            outreach += 1
        else:
            from brave.tasks.pipeline import discover_whatsapp_number_task

            _dispatch_or_inline(discover_whatsapp_number_task, str(rid))
            discovery += 1

    return {
        "status": "accepted",
        "moved": outreach + discovery,
        "outreach": outreach,
        "discovery": discovery,
    }


@router.patch(
    "/api/v1/dlq/{rio_id}/descarte",
    status_code=200,
    dependencies=[Depends(require_steward_or_bearer)],
)
def descarte_dlq_record(
    rio_id: uuid.UUID,
    db: Session = Depends(get_db),
) -> dict:
    """Steward rejects a DLQ record (routing → descarte).

    Sets routing='descarte' with dlq_reason='steward_rejected'.
    Writes audit log.
    """
    rio = db.get(RioRecord, rio_id)
    if rio is None:
        raise HTTPException(status_code=404, detail="RioRecord not found")

    before_state = {"routing": rio.routing, "dlq_reason": rio.dlq_reason}
    rio.routing = "descarte"
    rio.dlq_reason = "steward_rejected"

    write_audit(
        session=db,
        action="dlq_rejected",
        entity_type=rio.entity_type,
        record_id=rio.id,
        before_state=before_state,
        after_state={"routing": "descarte", "dlq_reason": "steward_rejected"},
        actor="steward",
    )
    return {"status": "ok", "routing": "descarte", "rio_id": str(rio_id)}
