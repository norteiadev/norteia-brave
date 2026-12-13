"""Atrativos operator API — audited stage transitions for atrativos (UI-PAINEL-2).

Endpoints:
  PATCH /api/v1/atrativos/{rio_id}/transition — generic, audited stage transition
  POST  /api/v1/atrativos/promote-bulk        — dry-run + batch promote of DLQ atrativos

Security (T-17.1-03-03):
  - require_steward_or_bearer (mutation)
  - `_ATRATIVO_ALLOWED_EDGES` is the server-side edge allow-list (the atrativo twin
    of the client mapDrop): any (expected, to) pair absent from it returns 409 and
    NEVER mutates; every ("mar", *) edge is absent so a live Mar record is never moved.

Borderline promotion (the ("rio","mar") edge) flows through the standard reliability gate
(validate_and_promote_rio): validacao_humana=100 → re-score → promote only when the
score crosses threshold_mar. The former mar_ready promote-override bypass was removed —
under the binary Mar/DLQ threshold a validated attraction reaches Mar directly when it
qualifies.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from brave.api.deps import (
    get_db,
    get_publish_enqueue,
    require_editing_unlocked,
    require_steward_or_bearer,
)
from brave.api.routers.cms import _ROUTING_TO_COLUMN, TransitionBody
from brave.config.runtime import load_effective_config
from brave.core.mar.publication import promote
from brave.core.mar.service import (
    NOME_EM_INGLES_REASON,
    _attraction_review_recent,
    english_name_pending,
)
from brave.core.models import MarRecord, RioRecord
from brave.core.rio.normalize import name_key
from brave.core.rio.routing import STICKY_DLQ_REASONS
from brave.observability.audit import write_audit

router = APIRouter()
logger = structlog.get_logger(__name__)


# Server-side ATRATIVO edge allow-list — the atrativo twin of the client mapDrop
# (keyed by (expected_column, to_column) → handler tag). Mirrors the destino
# _ALLOWED_EDGES posture: any (expected, to) pair absent from it returns 409 and
# NEVER mutates; every ("mar", *) edge is absent (T-17.1-03-03). The into-whatsapp
# edge is sub_state-guarded and delegates to the audited gate approve — it never
# duplicates the outreach dispatch.
_ATRATIVO_ALLOWED_EDGES: dict[tuple[str, str], str] = {
    ("rio", "dlq"): "send_to_review",      # force send-to-review
    ("dlq", "rio"): "reprocess",           # reopen / reprocess (NEW backward edge)
    ("rio", "mar"): "promote",             # borderline promotion via the reliability gate
    ("rio", "descarte"): "descarte",       # descarte
    # Rio/DLQ column merge: an atrativo at routing=in_progress OR dlq now rests in
    # the single "Rio · revisão" column (keyed "dlq"), so its promote/descarte edges
    # must be reachable from "dlq" too (mirrors the destino _ALLOWED_EDGES, which
    # already carries dlq→mar / dlq→descarte). The "rio"-keyed twins above stay for
    # back-compat but are now unreachable (no card reports column "rio").
    ("dlq", "mar"): "promote",
    ("dlq", "descarte"): "descarte",
    ("whatsapp", "whatsapp"): "gate_approve",  # delegate to atrativos_gate approve
}


@router.patch(
    "/api/v1/atrativos/{rio_id}/transition",
    status_code=200,
    dependencies=[Depends(require_steward_or_bearer), Depends(require_editing_unlocked)],
)
def transition_atrativo(
    rio_id: uuid.UUID,
    body: TransitionBody,
    db: Session = Depends(get_db),
    enqueue: Callable[[str], Any] = Depends(get_publish_enqueue),
) -> dict:
    """Generic, audited stage transition for an atrativo (UI-PAINEL-2).

    Server-side `_ATRATIVO_ALLOWED_EDGES` is the security boundary (the atrativo
    twin of the client mapDrop): only allow-listed (expected, to) edges mutate;
    everything else — notably every mar → * edge — returns 409 and never touches
    the record. The into-whatsapp edge is sub_state-guarded (only from
    `aguardando_consulta_whatsapp`) and DELEGATES to the audited gate approve —
    it never duplicates the outreach dispatch. All other edges reuse an existing
    helper (no new pipeline logic), write one audit row, then commit.
    """
    rio = db.get(RioRecord, rio_id)
    if rio is None:
        raise HTTPException(status_code=404, detail="RioRecord not found")

    edge = _ATRATIVO_ALLOWED_EDGES.get((body.expected, body.to))
    if edge is None:
        # Unmapped (incl. every mar → *) — reject BEFORE any mutation.
        raise HTTPException(status_code=409, detail="transição não suportada")

    if edge == "gate_approve":
        # Into-whatsapp is sub_state-guarded (NOT routing-guarded). Only valid from
        # aguardando_consulta_whatsapp; delegate to the audited gate approve, which
        # owns the outreach dispatch + audit + commit. Never duplicate it here.
        if rio.sub_state != "aguardando_consulta_whatsapp":
            raise HTTPException(
                status_code=409,
                detail=(
                    "into-whatsapp válido apenas a partir de "
                    "sub_state 'aguardando_consulta_whatsapp'"
                ),
            )
        from brave.api.routers.atrativos_gate import approve_whatsapp_gate

        return approve_whatsapp_gate(rio_id, db)

    # Optimistic concurrency: the caller's `expected` column must still be current.
    current_column = _ROUTING_TO_COLUMN.get(rio.routing, rio.routing)
    if current_column != body.expected:
        raise HTTPException(
            status_code=409,
            detail=f"coluna atual é '{current_column}', esperado '{body.expected}'",
        )

    before_state = {"column": body.expected, "routing": rio.routing, "sub_state": rio.sub_state}

    if edge == "promote":
        # Borderline promotion flows through the standard reliability gate via the
        # publication module, which audits (transition_mar / promote_held), commits
        # and enqueues the publish — do not fall through to the generic audit.
        p = promote(
            db, rio, actor="steward", enqueue=enqueue,
            action="transition_mar", held_action="promote_held",
            waive_recency=True,
        )
        if p.routing != "mar":
            # D1: the reliability/liveness gate held the record in the Rio — 409 with
            # the reason so the UI shows "segurado no Rio" instead of a ghost Mar move.
            raise HTTPException(
                status_code=409,
                detail=(
                    "registro não cruzou o gate de confiabilidade e permanece no "
                    f"Rio (motivo: {p.held_reason or 'reprovado'})"
                ),
            )
        return {"status": "ok", "to": body.to}
    elif edge == "descarte":
        rio.routing = "descarte"
        rio.dlq_reason = "steward_rejected"
        rio.sub_state = None
    elif edge == "send_to_review":
        rio.routing = "dlq"
        rio.dlq_reason = "steward_sent_to_review"
        rio.sub_state = None
    elif edge == "reprocess":
        # Reopen: reset → re-score (reliability). Reuses the routing helper, no new machinery.
        from brave.config.runtime import load_effective_config
        from brave.core.rio.routing import reprocess_record

        reprocess_record(db, rio.id, load_effective_config(db).score)
        db.refresh(rio)

    write_audit(
        session=db,
        action=f"transition_{body.to}",
        entity_type=rio.entity_type,
        record_id=rio.id,
        before_state=before_state,
        after_state={"column": body.to, "routing": rio.routing},
        actor="steward",
    )
    db.commit()

    return {"status": "ok", "to": body.to}


class PromoteBulkBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uf: str | None = None
    # None = the lowest score promote() can still lift into Mar: threshold_mar minus the
    # human-validation weight it adds. Anything below is only ever held.
    min_score: float | None = None
    require_description: bool = True
    limit: int = Field(200, ge=1, le=200)
    dry_run: bool = True


def _query_promote_bulk_candidates(db: Session, uf: str | None) -> list[RioRecord]:
    # ponytail: unbounded SELECT, fine at the measured ~427-10k row DLQ scale;
    # add a hard cap if the DLQ ever grows past ~50k rows.
    # Also a record whose score crossed threshold_mar outside a promotion (ingest/enrichment
    # route it 'mar' with no MarRecord — only promote() writes one): a dead end otherwise,
    # reachable once threshold_mar sits below a TA record's top score (79).
    active_mar = select(MarRecord.id).where(
        MarRecord.rio_id == RioRecord.id, MarRecord.superseded_by_id.is_(None)
    )
    stmt = select(RioRecord).where(
        RioRecord.entity_type == "attraction",
        or_(RioRecord.routing == "dlq", and_(RioRecord.routing == "mar", ~active_mar.exists())),
    )
    if uf:
        stmt = stmt.where(RioRecord.uf == uf.upper())
    return list(db.execute(stmt.order_by(RioRecord.score.desc())).scalars().all())


# The deliberate verdicts (C5) minus no_recent_reviews, which the recency check below re-tests.
_BULK_EXCLUDED_REASONS = STICKY_DLQ_REASONS - {"no_recent_reviews"}


def _active_mar_keys(db: Session) -> tuple[set[str], set[tuple[str, str]]]:
    """google_place_id and (municipio_id, name_key) of every atrativo with an active Mar row."""
    stmt = (
        select(
            RioRecord.normalized["google_place_id"].as_string(),
            RioRecord.municipio_id,
            RioRecord.normalized["name"].as_string(),
        )
        .join(MarRecord, MarRecord.rio_id == RioRecord.id)
        .where(
            MarRecord.superseded_by_id.is_(None),
            RioRecord.routing == "mar",
            RioRecord.entity_type == "attraction",
        )
    )
    place_ids: set[str] = set()
    name_keys: set[tuple[str, str]] = set()
    for pid, municipio_id, name in db.execute(stmt).all():
        if pid:
            place_ids.add(pid)
        if municipio_id and name_key(name):
            name_keys.add((municipio_id, name_key(name)))
    return place_ids, name_keys


def _bucket_promote_bulk_candidates(
    rows: list[RioRecord],
    min_score: float,
    require_description: bool,
    taken_place_ids: set[str] | None = None,
    taken_name_keys: set[tuple[str, str]] | None = None,
) -> tuple[list[RioRecord], dict[str, int]]:
    """Split DLQ rows into promotable candidates + excluded-by-reason counts.

    Pure (no DB). First matching reason wins, so each row is counted once. A deliberate
    DLQ verdict (wrong/unconfirmed município, temporarily closed, ungrounded description,
    sent to review, error report) is never bulk-promoted: promote() would re-score past it
    and push it — those need the steward's per-card call. A row whose google_place_id is
    already in Mar (or taken by a higher-scored candidate — rows come score-desc) is a
    duplicate TA card of the same place and stays out; so is one whose name_key is taken
    in the same município (a twin card with another place_id, or none). A name held, or due
    to be held, for review (AJ-17) counts as a verdict: the gate would only park it again,
    after it had taken a ``limit`` slot.
    """
    taken = set(taken_place_ids or ())
    taken_names: set[tuple[str | None, str]] = set(taken_name_keys or ())
    candidates: list[RioRecord] = []
    excluded = {"verdict": 0, "below_score": 0, "no_description": 0, "recency": 0, "duplicate": 0}
    for rio in rows:
        normalized = rio.normalized or {}
        key = (rio.municipio_id, name_key(normalized.get("name")))
        if (
            rio.dlq_reason in _BULK_EXCLUDED_REASONS
            or rio.dlq_reason == NOME_EM_INGLES_REASON
            or english_name_pending(normalized)
        ):
            excluded["verdict"] += 1
        elif float(rio.score or 0.0) < min_score:
            excluded["below_score"] += 1
        elif require_description and not normalized.get("descricao_editorial"):
            excluded["no_description"] += 1
        elif not _attraction_review_recent(normalized):
            excluded["recency"] += 1
        elif normalized.get("google_place_id") in taken or key in taken_names:
            excluded["duplicate"] += 1
        else:
            candidates.append(rio)
            if normalized.get("google_place_id"):
                taken.add(normalized["google_place_id"])
            if all(key):
                taken_names.add(key)
    return candidates, excluded


@router.post(
    "/api/v1/atrativos/promote-bulk",
    status_code=200,
    dependencies=[Depends(require_steward_or_bearer), Depends(require_editing_unlocked)],
)
def promote_bulk_atrativos(
    body: PromoteBulkBody,
    db: Session = Depends(get_db),
    enqueue: Callable[[str], Any] = Depends(get_publish_enqueue),
) -> dict:
    """Batch twin of the single-card promote: same reliability gate, per-record.

    dry_run=True only counts (no commit, no audit, no push). dry_run=False promotes
    up to `limit` candidates, each in its own commit — a raise rolls back that one
    record and the loop goes on. Publish dispatch never fails the request: ids whose
    enqueue failed are listed in push_failed and stay pending for the outbox.
    """
    config = load_effective_config(db).score
    min_score = body.min_score
    if min_score is None:
        min_score = config.threshold_mar - config.weight_validacao_humana
    rows = _query_promote_bulk_candidates(db, body.uf)
    candidates, excluded = _bucket_promote_bulk_candidates(
        rows, min_score, body.require_description, *_active_mar_keys(db)
    )
    if body.dry_run:
        return {
            "min_score": min_score,
            "candidates": len(candidates),
            "excluded": excluded,
            "would_promote": min(len(candidates), body.limit),
        }

    batch_id = str(uuid.uuid4())
    # Ids up front: a rollback expires ORM instances, so re-fetch inside the loop.
    ids = [r.id for r in candidates[: body.limit]]
    promoted = 0
    held: list[dict] = []
    failed: list[dict] = []
    push_failed: list[str] = []
    for rid in ids:
        try:
            rio = db.get(RioRecord, rid)
            if rio is None:
                failed.append({"id": str(rid), "error": "not found"})
                continue
            p = promote(
                db, rio, actor="steward", enqueue=enqueue,
                action="transition_mar", held_action="promote_held",
                extra={"batch_id": batch_id}, config=config,
            )
            if p.routing == "mar":
                promoted += 1
                if not p.push_queued:
                    push_failed.append(str(rid))
            else:
                held.append({"id": str(rid), "reason": p.held_reason})
        except Exception as exc:  # noqa: BLE001 — one bad record never aborts the batch
            db.rollback()
            logger.warning("atrativo_promote_bulk_record_failed", rio_id=str(rid), error=str(exc))
            failed.append({"id": str(rid), "error": str(exc)})

    return {
        "batch_id": batch_id,
        "promoted": promoted,
        "held": held,
        "failed": failed,
        "push_failed": push_failed,
        "remaining": max(0, len(candidates) - len(ids)),
    }
