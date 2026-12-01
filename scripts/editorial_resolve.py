"""Resolve a UF's editorial claims into the outbox — the explicit step, dry run first.

``resolve_uf`` (brave.domains.editorial.resolver) writes ``normalized["editorial"]`` of the Rio
attractions and the ``editorial_destinations`` rows: the outbox the push beats send to norteia-api
(behind editorial_push_enabled). A dry run (the default) resolves inside this session's
transaction WITHOUT committing (``commit=False``), prints the destination outbox diff and rolls
everything back. --apply commits. Nothing is dispatched: no web validation, no push.

    python scripts/editorial_resolve.py --uf ES            # diff only, nothing written
    python scripts/editorial_resolve.py --uf ES --apply    # writes the outbox

The Celery path (``python -m brave.cli editorial-resolve ES``) writes straight away, no dry run.
"""

from __future__ import annotations

import argparse
from typing import Any

from sqlalchemy import select

from brave.config.settings import AppConfig
from brave.core.models import EditorialDestination
from brave.domains.editorial.resolver import resolve_uf
from brave.tasks.pipeline import _get_session, _load_config


def _effective_config(session: Any) -> AppConfig:
    return _load_config(session)


def _outbox(session: Any, uf: str) -> dict[str, tuple[str, dict[str, Any]]]:
    return {
        row.source_ref: (row.tourist_name, dict(row.fields or {}))
        for row in session.scalars(
            select(EditorialDestination).where(EditorialDestination.uf == uf)
        )
    }


def outbox_diff(
    before: dict[str, tuple[str, dict[str, Any]]], after: dict[str, tuple[str, dict[str, Any]]]
) -> tuple[list[str], dict[str, int]]:
    """One line per destination row that changes (``+`` new, ``~`` changed, ``-`` emptied) and
    the counts. A changed row lists ``+col`` added, ``~col`` new value, ``-col`` gone."""
    lines: list[str] = []
    counts = {"new": 0, "changed": 0, "emptied": 0}
    for ref in sorted(after):
        name, fields = after[ref]
        old = before.get(ref, ("", {}))[1]
        if fields == old:
            continue
        if ref not in before or not old:
            if fields:
                counts["new"] += 1
                lines.append(f"+ {ref} {name}: {', '.join(sorted(fields))}")
            continue
        if not fields:
            counts["emptied"] += 1
            lines.append(f"- {ref} {name}: emptied ({', '.join(sorted(old))})")
            continue
        counts["changed"] += 1
        parts = [f"+{c}" for c in sorted(set(fields) - set(old))]
        parts += [f"~{c}" for c in sorted(set(fields) & set(old)) if fields[c] != old[c]]
        parts += [f"-{c}" for c in sorted(set(old) - set(fields))]
        lines.append(f"~ {ref} {name}: {', '.join(parts)}")
    return lines, counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--uf", required=True)
    parser.add_argument("--apply", action="store_true", help="commit (default: dry run)")
    args = parser.parse_args(argv)
    uf = args.uf.upper()
    session, _ = _get_session()
    try:
        cfg = _effective_config(session)
        before = _outbox(session, uf)
        result = resolve_uf(session, uf, sources=cfg.editorial_sources, commit=False)
        lines, counts = outbox_diff(before, _outbox(session, uf))
        verb = "changed" if args.apply else "would change"
        print(f"editorial resolve {uf} — {'APPLY' if args.apply else 'DRY RUN (nothing written)'}")
        print(f"claims: {dict(sorted(result.claims.items()))}")
        print(
            f"attractions: {result.attractions_written} editorial dicts {verb}, "
            f"{result.attractions_cleared} cleared"
        )
        print(
            f"{sum(counts.values())} destination rows {verb}: {counts['new']} new, "
            f"{counts['changed']} changed, {counts['emptied']} emptied"
        )
        for line in lines:
            print(f"  {line}")
        if args.apply:
            session.commit()
        else:
            session.rollback()
        return 0
    finally:
        session.rollback()
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
