"""Match claims to Brave records and resolve ONE value per column.

``resolve_uf`` is idempotent and re-runnable (Rio changes between runs, so every non-volatile
claim of the UF is re-matched each time):

  1. match each (post, entity) group: attractions by KML coordinate (``matching``), the
     destination by municipality → IBGE; the claim rows are updated with the verdict;
  2. per matched attraction and column keep the value of the most recent post
     (``published_time``, ties by URL — deterministic) and write the dict under
     ``rio_records.normalized["editorial"]`` with ONE atomic UPDATE (``jsonb_set`` on that key;
     no read-modify-write of the whole column, so a concurrent writer of another key cannot be
     clobbered by a stale snapshot). ``processed_at`` is bumped only when the dict actually
     changed — it is what makes the Mar outbox republish, and what keeps a second run silent.
     A column that lost its claim stays in the dict as ``None`` (tombstone), so the push lists
     it in ``editorial_cleared`` (once the API holds a copy) and norteia-api zeroes exactly
     those columns; a column never filled gets none;
  3. per matched destination (a column's value: by source, copy_destino > mtur > any other,
     then the most recent post), upsert ``editorial_destinations`` (its own outbox: destinations
     are not in Mar). Its ``source_ref`` is the one the API already has: the most common
     ``parent_source_ref`` of the município's attractions, else ``ibge:<UF>:<ibge>``.

A matched claim of a PERISHABLE column whose post is over a year old turns
``pending_validation`` instead (``schema.needs_validation``) and is not written until the web
check (``validate.py``) confirms it. Claims in any other status (``held_volatile``,
``superseded``, ``outdated``, …) are never matched, resolved or pushed.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

import structlog
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from brave.core.models import (
    EditorialClaim,
    EditorialDestination,
    EditorialDocument,
    Municipio,
    RioRecord,
)
from brave.domains.editorial.matching import (
    Match,
    RioCandidate,
    match_attraction,
    match_destination,
)
from brave.domains.editorial.matching import (
    Municipio as MunicipioRef,
)
from brave.domains.editorial.schema import (
    ATTRACTION_PUSHED,
    DESTINATION_PUSHED,
    DESTINATION_SOURCE_RANK,
    RESOLVABLE_STATUSES,
    needs_validation,
)

logger = structlog.get_logger(__name__)

DIRECT = "direct"  # match_method of a claim written for a known record (editorial/web.py)


@dataclass
class ResolveResult:
    claims: dict[str, int] = field(default_factory=dict)  # status -> count (non-volatile)
    attractions_written: int = 0  # Rio rows whose editorial dict changed
    attractions_cleared: int = 0
    destinations_changed: int = 0


# A column that was in ``normalized["editorial"]`` and lost its matched claim is not dropped from
# the dict: it stays as a null (a tombstone), because ``service.build_push_payload`` lists a key
# present as None in ``payload["editorial_cleared"]`` (when a push_hash says the API holds a
# copy) and norteia-api zeroes only the listed columns — a key that is merely absent leaves the
# old text there (and a null value is ignored by the API). A column never filled gets no
# tombstone. Old tombstones are kept (idempotent).
_MERGED_EDITORIAL = """
    (CAST(:val AS jsonb) || coalesce(
        (SELECT jsonb_object_agg(e.key, 'null'::jsonb)
           FROM jsonb_each(CASE WHEN jsonb_typeof(CAST(normalized AS jsonb) -> 'editorial') = 'object'
                                THEN CAST(normalized AS jsonb) -> 'editorial'
                                ELSE '{}'::jsonb END) AS e
          WHERE NOT jsonb_exists(CAST(:val AS jsonb), e.key)),
        '{}'::jsonb))
"""
# clock_timestamp(), not now(): now() is the TRANSACTION start, which can precede a
# push_attempted_at stamped meanwhile and make the Mar outbox think the row is not newer.
_SET_EDITORIAL = text(
    f"""
    UPDATE rio_records
       SET normalized = CAST(
               jsonb_set(coalesce(CAST(normalized AS jsonb), '{{}}'::jsonb),
                         '{{editorial}}', {_MERGED_EDITORIAL}, true) AS json),
           processed_at = clock_timestamp()
     WHERE canonical_key = :key AND uf = :uf AND entity_type = 'attraction'
       AND (CAST(normalized AS jsonb) -> 'editorial') IS DISTINCT FROM {_MERGED_EDITORIAL}
    """
)
# No matched claim left at all: every column that still has a value turns into a tombstone.
_CLEAR_EDITORIAL = text(
    """
    UPDATE rio_records
       SET normalized = CAST(
               jsonb_set(CAST(normalized AS jsonb), '{editorial}',
                         (SELECT jsonb_object_agg(e.key, 'null'::jsonb)
                            FROM jsonb_each(CAST(normalized AS jsonb) -> 'editorial') AS e),
                         false) AS json),
           processed_at = clock_timestamp()
     WHERE uf = :uf AND entity_type = 'attraction'
       AND jsonb_typeof(CAST(normalized AS jsonb) -> 'editorial') = 'object'
       AND EXISTS (SELECT 1 FROM jsonb_each(CAST(normalized AS jsonb) -> 'editorial') AS e
                    WHERE e.value <> 'null'::jsonb)
       AND canonical_key <> ALL(CAST(:keep AS text[]))
    """
)


def _load_candidates(
    session: Session, uf: str
) -> list[tuple[RioCandidate, str | None, str | None]]:
    """The UF's live attractions: (candidate, municipio_id, parent_source_ref)."""
    n = RioRecord.normalized
    rows = session.execute(
        select(
            RioRecord.canonical_key,
            func.coalesce(n["name"].as_string(), n["nome"].as_string()),
            n["lat"].as_float(),
            n["lon"].as_float(),
            func.coalesce(n["municipio"].as_string(), n["municipio_nome"].as_string()),
            RioRecord.municipio_id,
            n["parent_source_ref"].as_string(),
        ).where(
            RioRecord.uf == uf,
            RioRecord.entity_type == "attraction",
            RioRecord.routing != "descarte",
            RioRecord.canonical_key.isnot(None),
        )
    ).all()
    return [
        (RioCandidate(k, name or "", lat, lon, muni), ibge, parent)
        for k, name, lat, lon, muni, ibge, parent in rows
        if name
    ]


def _newest(claims: list[EditorialClaim], *, by_source: bool = False) -> dict[str, Any]:
    """column -> value of the most recent post (published_time, then URL: deterministic).
    ``by_source`` (destinations): the source's rank comes first (``DESTINATION_SOURCE_RANK``:
    copy_destino > mtur > the rest), however old; within one rank the rule above decides."""
    best: dict[str, tuple[tuple[int, date, str], Any]] = {}
    for c in claims:
        rank = (
            DESTINATION_SOURCE_RANK.get(c.source, 0) if by_source else 0,
            c.published_time or date.min,
            c.document_url,
        )
        if c.field not in best or rank > best[c.field][0]:
            best[c.field] = (rank, c.value)
    return {f: v for f, (_, v) in best.items()}


def _with_tombstones(fields: dict[str, Any], row: EditorialDestination | None) -> dict[str, Any]:
    """``fields`` plus, for a row the API already holds (``push_hash``), every pushed column it
    had that ``fields`` lost, as None: a tombstone, which the destination payload lists in
    ``editorial_cleared`` (the API ignores a null). A row never sent just drops the column.
    Old tombstones are kept (idempotent); only DESTINATION_PUSHED columns."""
    if row is None or not row.push_hash:
        return fields
    gone = {c: None for c in (row.fields or {}) if c not in fields and c in DESTINATION_PUSHED}
    return {**fields, **gone}


def _usable(value: Any) -> bool:
    return bool(value.strip()) if isinstance(value, str) else bool(value)


def _match_group(
    kind: str,
    name: str,
    municipio: str | None,
    doc: EditorialDocument,
    candidates: list[RioCandidate],
    municipios: list[MunicipioRef],
) -> Match:
    if kind == "atrativo":
        return match_attraction(name, municipio, doc.kml_points or [], candidates)
    m = match_destination(municipio or name, municipios)
    if m.status == "unmatched" and municipio and municipio != name:
        m = match_destination(name, municipios)
    return m


def resolve_uf(
    session: Session,
    uf: str,
    *,
    today: date | None = None,
    sources: Collection[str] | None = None,
    commit: bool = True,
) -> ResolveResult:
    """``sources`` limits the resolution to the claims of those document sources (None = every
    source). Claims of another source keep their status and stop backing any value: an
    attraction or destination only they backed is cleared (never deleted).

    COMMITS by default: what it writes (normalized["editorial"], editorial_destinations) is the
    outbox the beats push to norteia-api. ``commit=False`` only flushes, so the caller's rollback
    undoes it (scripts/editorial_resolve.py's dry run) — and a "test" or "check" that calls it
    without that flag is a real write (the 2026-12-01 incident)."""
    uf = uf.upper()
    today = today or date.today()
    result = ResolveResult()
    loaded = _load_candidates(session, uf)
    candidates = [c for c, _, _ in loaded]
    municipios = [
        MunicipioRef(code, nome)
        for code, nome in session.execute(
            select(Municipio.ibge_code, Municipio.nome).where(Municipio.uf == uf)
        )
    ]

    rows = session.execute(
        select(EditorialClaim, EditorialDocument)
        .join(EditorialDocument, EditorialDocument.url == EditorialClaim.document_url)
        .where(
            EditorialDocument.uf == uf,
            EditorialClaim.status.in_(RESOLVABLE_STATUSES),
            *([EditorialDocument.source.in_(list(sources))] if sources is not None else []),
        )
    ).all()

    # 1. match (post, entity) groups
    groups: dict[tuple[str, str, str], list[EditorialClaim]] = {}
    docs: dict[str, EditorialDocument] = {}
    for claim, doc in rows:
        groups.setdefault((claim.document_url, claim.entity_kind, claim.entity_name), []).append(
            claim
        )
        docs[doc.url] = doc
    for (url, kind, name), claims in groups.items():
        if all(c.match_method == DIRECT for c in claims):
            # written for a known record (the web source): nothing to match
            for c in claims:
                result.claims[c.status] = result.claims.get(c.status, 0) + 1
            continue
        m = _match_group(kind, name, claims[0].municipio_text, docs[url], candidates, municipios)
        for c in claims:
            status = m.status
            if (
                status == "matched"
                and c.validation_verdict != "confirmado"
                and needs_validation(c.entity_kind, c.field, c.published_time, today, c.source)
            ):
                status = "pending_validation"  # matched, but not sent on an old post's word
            c.status, c.canonical_key, c.match_method = status, m.canonical_key, m.method
            c.match_score = m.score if m.status == "matched" else None
            c.lat, c.lon = m.lat, m.lon
            result.claims[status] = result.claims.get(status, 0) + 1
    session.flush()

    # 2. attractions → normalized["editorial"]
    by_key: dict[str, list[EditorialClaim]] = {}
    by_ibge: dict[str, list[EditorialClaim]] = {}
    for claim, _ in rows:
        if claim.status != "matched" or not _usable(claim.value) or claim.canonical_key is None:
            continue
        if claim.entity_kind == "atrativo" and claim.field in ATTRACTION_PUSHED:
            by_key.setdefault(claim.canonical_key, []).append(claim)
        elif claim.entity_kind == "destino" and claim.field in DESTINATION_PUSHED:
            by_ibge.setdefault(claim.canonical_key, []).append(claim)

    keep: list[str] = []
    for key, claims in by_key.items():
        editorial = _newest(claims)
        keep.append(key)
        val = json.dumps(editorial, ensure_ascii=False, sort_keys=True)
        result.attractions_written += session.execute(
            _SET_EDITORIAL, {"val": val, "key": key, "uf": uf}
        ).rowcount  # type: ignore[attr-defined]  # a DML Result is a CursorResult
    result.attractions_cleared = session.execute(
        _CLEAR_EDITORIAL, {"uf": uf, "keep": keep}
    ).rowcount  # type: ignore[attr-defined]

    # 3. destinations → editorial_destinations (the outbox)
    parents: dict[str, Counter[str]] = {}
    names: dict[str, Counter[str]] = {}
    for cand, ibge, parent in loaded:
        if ibge and parent:
            parents.setdefault(ibge, Counter())[parent] += 1
        if ibge and cand.municipio:
            names.setdefault(ibge, Counter())[cand.municipio] += 1
    nome_of = {m.ibge_code: m.nome for m in municipios}

    def top(counter: Counter[str] | None) -> str | None:
        return min(counter, key=lambda v: (-counter[v], v)) if counter else None

    for ibge, claims in by_ibge.items():
        fields = _newest(claims, by_source=True)  # copy_destino > mtur > the rest
        source_ref = top(parents.get(ibge)) or f"ibge:{uf}:{ibge}"
        tourist_name = top(names.get(ibge)) or nome_of.get(ibge, "")
        row = session.get(EditorialDestination, source_ref)
        fields = _with_tombstones(fields, row)
        if row is None:
            session.add(
                EditorialDestination(
                    source_ref=source_ref,
                    uf=uf,
                    municipio_ibge=ibge,
                    tourist_name=tourist_name,
                    fields=fields,
                )  # fmt: skip
            )
        elif (row.fields, row.tourist_name, row.municipio_ibge, row.uf) != (
            fields,
            tourist_name,
            ibge,
            uf,
        ):
            row.fields, row.tourist_name, row.municipio_ibge, row.uf = (
                fields,
                tourist_name,
                ibge,
                uf,
            )
            row.pushed_at = row.push_error = (
                None  # pending again (push_hash is kept for the compare)
            )
            row.updated_at = datetime.now(UTC)
        else:
            continue
        result.destinations_changed += 1

    # A row no longer backed by a matched claim (its columns went to pending_validation /
    # outdated / …, or the municipality lost them all) must not keep — nor re-send — the old
    # values. It is emptied, never deleted (retention): the claims hold the history. A row the
    # API never got becomes {} (neither pending nor sent); one it holds (push_hash) keeps every
    # column as a tombstone and is pending, so the push clears them (editorial_cleared).
    current = {top(parents.get(ibge)) or f"ibge:{uf}:{ibge}" for ibge in by_ibge}
    for stale in session.scalars(
        select(EditorialDestination).where(
            EditorialDestination.uf == uf, EditorialDestination.has_fields()
        )
    ):
        if stale.source_ref not in current:
            emptied = _with_tombstones({}, stale)
            if emptied == stale.fields:
                continue  # already only tombstones: nothing new to say
            stale.fields, stale.push_error = emptied, None
            if emptied:
                stale.pushed_at = None
            stale.updated_at = datetime.now(UTC)
            result.destinations_changed += 1

    if commit:
        session.commit()
    else:
        session.flush()
    logger.info(
        "editorial_resolved", uf=uf, claims=result.claims, written=result.attractions_written,
        cleared=result.attractions_cleared, destinations=result.destinations_changed,
    )  # fmt: skip
    return result
