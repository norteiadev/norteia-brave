"""Import the seed spreadsheets as the editorial source ``mtur`` (claims, no LLM).

Reads the Mtur seed, the RAW report, the Atividades per UF, Victor's and the Explorador's xlsx
under <dir> and stores each row as an ``editorial_documents`` row (url ``mtur://<file>/<ibge>[/<name>]``)
with its version and claims. Idempotent: a second run on the same files writes nothing; a changed row
is a new version and its old claims are superseded; nothing is deleted. The files are only read.

Dry run unless --apply (a dry run only reads the database, then prints what would be written);
--dry-run says so explicitly, and --dry-run with --apply is an error.

    python scripts/mtur_seed_import.py "<dir>" [--dry-run | --apply]

``--apply`` needs the user's authorisation (docs/agents/pipeline.md); after it, run
``editorial_resolve`` for the UFs so the claims reach the outbox.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from brave.domains.editorial import mtur_seed
from brave.tasks.pipeline import _get_session


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("directory", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="only report (the default)")
    mode.add_argument("--apply", action="store_true", help="write")
    args = parser.parse_args(argv)
    if not args.directory.is_dir():
        print(f"not a directory: {args.directory}", file=sys.stderr)
        return 2
    session, _ = _get_session()
    try:
        reports = mtur_seed.import_dir(session, args.directory, apply=args.apply)
        if args.apply:
            session.commit()
        else:
            session.rollback()
        print(mtur_seed.render(reports, apply=args.apply))
    finally:
        session.rollback()
        session.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
