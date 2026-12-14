"""Município × Google address: move an attraction, or flag it for the steward (issue #187).

A TripAdvisor attraction's município is the geo TA grouped the card under, not its address
(Eco Park listed under Corumbá, address in Campo Grande). ``apply_address_municipio`` compares
it with the município of the Google match and moves the record when the address is
unambiguous; ``move_municipio`` is the move itself, shared with the steward's Painel edit.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from brave.config.settings import ScoreConfig
from brave.core.models import Municipio, RioRecord
from brave.core.rio.routing import (
    DISTRITO_KEYS,
    GOOGLE_MUNICIPIO_KEY,
    MUNICIPIO_ENDERECO_KEY,
    MUNICIPIO_REVISAR_KEY,
    MUNICIPIO_STEWARD_KEY,
)
from brave.observability.audit import write_audit
from brave.observability.record_events import record_event
from brave.shared.destino import ensure_destino

ACTOR = "municipio_endereco"


def move_municipio(
    session: Session,
    config: ScoreConfig,
    rio: RioRecord,
    normalized: Mapping[str, Any],
    municipio: Municipio,
) -> dict[str, Any]:
    """The ``normalized`` keys that moving ``rio`` to ``municipio`` rewrites.

    Ensures the parent destino and sets the ``rio.municipio_id`` column; the caller merges the
    keys and writes the audit row.
    """
    parent_rio_id, parent_source_ref, parent_mar_id = ensure_destino(
        session, config, ibge_code=municipio.ibge_code, nome=municipio.nome, uf=municipio.uf
    )
    code = municipio.ibge_code
    changes: dict[str, Any] = {
        "municipio": municipio.nome,
        "municipio_id": code,
        "parent_rio_id": str(parent_rio_id),
        "parent_source_ref": parent_source_ref,
        "parent_mar_id": str(parent_mar_id) if parent_mar_id else None,
    }
    if rio.municipio_id != code and normalized.get("distrito_municipio_ibge") != code:
        changes.update({k: None for k in DISTRITO_KEYS if normalized.get(k) is not None})
    if normalized.get("ta_uf") not in (None, rio.uf):
        # TA's other-UF verdict holds a record out of Places/copy: it has just been placed.
        changes["ta_uf"] = None
    if normalized.get(MUNICIPIO_REVISAR_KEY):
        changes[MUNICIPIO_REVISAR_KEY] = None
    rio.municipio_id = code
    return changes


def judge_address_municipio(
    session: Session, rio: RioRecord, google: Mapping[str, Any]
) -> tuple[str | None, Municipio | None]:
    """(verdict, target) for ``rio`` against a Google result's município. Reads only.

    ``google`` is the Places client shape: municipio_nome, municipio_ibge, uf_short,
    municipio_from_locality. Verdicts: None (not judged: not a TA attraction, no município in
    the address, descarte, or the steward set it), "ok" (same município), "mover" (target
    set), or the steward-review reason "outra_uf" / "so_localidade" / "nao_resolvido".
    """
    if (
        rio.entity_type != "attraction"
        or not (rio.canonical_key or "").startswith("tripadvisor:")
        or not google.get("municipio_nome")
        or rio.routing == "descarte"
        or (rio.normalized or {}).get(MUNICIPIO_STEWARD_KEY)
    ):
        return None, None
    code = google.get("municipio_ibge") or ""
    if code and code == rio.municipio_id:
        return "ok", None
    uf_short = google.get("uf_short") or ""
    if uf_short and uf_short != rio.uf:
        return "outra_uf", None
    if google.get("municipio_from_locality"):
        return "so_localidade", None  # locality can name a distrito, or a namesake
    target = session.get(Municipio, code) if code and uf_short else None
    if target is None or target.uf != rio.uf:
        return "nao_resolvido", None
    return "mover", target


def apply_address_municipio(
    session: Session, config: ScoreConfig, rio: RioRecord, google: Mapping[str, Any]
) -> str | None:
    """Record Google's município on ``rio`` and act on a divergence. Returns the verdict.

    "mover" moves the record (MUNICIPIO_ENDERECO_KEY, audit row) so no source moves it back;
    a doubtful divergence writes MUNICIPIO_REVISAR_KEY for the steward, without moving.

    ``rio`` must be persistent with no unflushed change to ``normalized`` or ``municipio_id``:
    both are re-read under FOR UPDATE, so a steward edit made during the Google call wins.
    The caller owns the transaction.
    """
    if not google.get("municipio_nome") or not (rio.canonical_key or "").startswith("tripadvisor:"):
        return None
    session.refresh(rio, ["normalized", "municipio_id"], with_for_update=True)
    normalized = dict(rio.normalized or {})
    code = google.get("municipio_ibge") or None
    normalized[GOOGLE_MUNICIPIO_KEY] = code
    verdict, target = judge_address_municipio(session, rio, google)
    now = datetime.now(UTC)
    event: str | None = None
    if verdict == "ok":
        if normalized.get(MUNICIPIO_REVISAR_KEY):
            normalized[MUNICIPIO_REVISAR_KEY] = None
    elif target is not None:
        previous = rio.municipio_id
        changes = move_municipio(session, config, rio, normalized, target)
        before = {k: normalized.get(k) for k in changes}
        normalized.update(changes)
        normalized[MUNICIPIO_ENDERECO_KEY] = {
            "de": previous,
            "para": target.ibge_code,
            "at": now.isoformat(),
        }
        if rio.routing == "mar":
            rio.processed_at = now  # sync._needs_sync: the outbox republishes it
        write_audit(
            session=session,
            action="municipio_endereco_moved",
            entity_type=rio.entity_type,
            record_id=rio.id,
            before_state={**before, "municipio_id": previous},
            after_state=changes,
            actor=ACTOR,
        )
        event = f"Município corrigido pelo endereço do Google: {target.nome}"
    elif verdict is not None:
        flag = {
            "motivo": verdict,
            "google_municipio": google.get("municipio_nome"),
            "google_uf": google.get("uf_short") or None,
            GOOGLE_MUNICIPIO_KEY: code,
        }
        old = normalized.get(MUNICIPIO_REVISAR_KEY) or {}
        if any(old.get(k) != v for k, v in flag.items()):
            normalized[MUNICIPIO_REVISAR_KEY] = {**flag, "at": now.isoformat()}
            event = (
                f"Endereço no Google em {google.get('municipio_nome')}/"
                f"{google.get('uf_short') or '?'} diverge do município — revisão humana"
            )
    rio.normalized = normalized
    flag_modified(rio, "normalized")
    if event:
        canonical_key = rio.canonical_key or ""
        record_event(
            session,
            source="tripadvisor",
            source_ref=canonical_key,
            stage=ACTOR,
            status="ok" if verdict == "mover" else "skip",
            message=event,
            entity_type=rio.entity_type,
            uf=rio.uf,
            rio_id=rio.id,
            data={"verdict": verdict, "google_municipio_ibge": code},
        )
    session.flush()
    return verdict
