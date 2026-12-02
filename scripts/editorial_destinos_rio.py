"""Give every destination of the editorial outbox its IBGE destino in Rio (#176), dry run first.

The image lane only sees rio_records. No external call. A dry run (the default) creates them
inside this session's transaction, prints the counts and rolls everything back; --apply commits,
one UF at a time. Idempotent: a second run creates nothing.

    python scripts/editorial_destinos_rio.py --uf ES            # counts only, nothing written
    python scripts/editorial_destinos_rio.py --all --apply      # every UF of the outbox
"""

from __future__ import annotations

import argparse

from sqlalchemy import select

from brave.core.models import EditorialDestination
from brave.domains.editorial.destinos_rio import ensure_outbox_destinos
from brave.tasks.pipeline import _get_session, _load_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--uf")
    scope.add_argument("--all", action="store_true", help="every UF of the outbox")
    parser.add_argument("--apply", action="store_true", help="commit (default: dry run)")
    args = parser.parse_args(argv)
    session, _ = _get_session()
    try:
        config = _load_config(session).score
        ufs = (
            [args.uf.upper()]
            if args.uf
            else session.scalars(
                select(EditorialDestination.uf).distinct().order_by(EditorialDestination.uf)
            ).all()
        )
        print(
            f"editorial destinos → Rio — {'APPLY' if args.apply else 'DRY RUN (nothing written)'}"
        )
        verb = "criados" if args.apply else "seriam criados"
        outbox = missing = created = 0
        for uf in ufs:
            result = ensure_outbox_destinos(session, config, uf)
            if args.apply:
                session.commit()
            else:
                session.rollback()
            line = f"{uf}: {result.outbox} no outbox, {result.missing} sem Rio, {result.created} {verb}"
            if result.odd_refs:
                line += f", {len(result.odd_refs)} fora do padrão: {', '.join(result.odd_refs)}"
            print(line)
            outbox += result.outbox
            missing += result.missing
            created += result.created
        print(f"total: {outbox} no outbox, {missing} sem Rio, {created} {verb}")
        return 0
    finally:
        session.rollback()
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
