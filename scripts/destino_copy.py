"""Write the destinations' description in the Norteia voice (editorial source ``copy_destino``).

One Parallel search + one Gemini call per destination of the UF that has a Mtur seed row and no
live description (or one older than its Mtur row): brave.domains.editorial.destino_copy. A dry run
(the default) only reads the database and prints the destinations, their contexts and the
estimated cost; --apply is PAID, needs RUN_REAL_EXTERNALS and the user's ok, and writes ONLY the
copy_destino documents, versions and claims. No beat, no scheduled task.

It never resolves: the resolver commits and fills the destination outbox the beat pushes (the
2026-12-01 incident), so that is a separate, explicit step, dry run first:

    python scripts/destino_copy.py --uf ES [--limit N] [--apply]
    python scripts/editorial_resolve.py --uf ES            # the outbox diff, nothing written
    python scripts/editorial_resolve.py --uf ES --apply    # writes; the push is the next gate
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from typing import Any

from brave.clients.factory import Clients, clients_for
from brave.clients.llm import gemini_is_priced
from brave.config.settings import AppConfig
from brave.domains.editorial.destino_copy import LANE, fill, pending_destinos
from brave.tasks.pipeline import _get_session, _load_config, _using

SHOWN_CONTEXTS = 3  # full contexts printed; the rest one line each


def _effective_config(session: Any) -> AppConfig:
    return _load_config(session)


def _missing_key(cfg: AppConfig, model: str) -> str | None:
    """Why the paid clients cannot run, checked before any call (the atrativo cascade's
    factory.check_search does the same): the writer's key and Parallel's key and mode."""
    if model.startswith("gemini-") and not cfg.llm.gemini_api_key:
        return f"model {model!r} needs BRAVE_LLM_GEMINI_API_KEY"
    if "/" in model and not cfg.llm.openrouter_api_key:
        return f"model {model!r} needs BRAVE_LLM_OPENROUTER_API_KEY"
    return Clients(cfg).check_parallel()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--uf", required=True)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--apply", action="store_true", help="PAID: search + write + store")
    args = parser.parse_args(argv)
    uf = args.uf.upper()
    session, _ = _get_session()
    try:
        cfg = _effective_config(session)
        model = cfg.destino_copy_model
        if args.apply:
            if not cfg.run_real_externals:
                print("--apply needs RUN_REAL_EXTERNALS=true (real clients)", file=sys.stderr)
                return 2
            if model.startswith("gemini-") and not gemini_is_priced(model):
                print(f"no Gemini price for {model!r}: refusing to spend", file=sys.stderr)
                return 2
            if (reason := _missing_key(cfg, model)) is not None:
                print(f"--apply refused before any paid call: {reason}", file=sys.stderr)
                return 2
        targets = pending_destinos(session, uf, limit=args.limit)
        usd = len(targets) * cfg.destino_copy_est_usd_per_entity
        print(
            f"destino copy {uf} — {'APPLY' if args.apply else 'DRY RUN (no paid call)'}: "
            f"{len(targets)} destinations, model {model}, estimated US$ {usd:.4f}"
        )
        for i, t in enumerate(targets):
            print(f"\n{t.ibge} {t.nome}/{t.uf}: {len(t.context)} context fields")
            if i < SHOWN_CONTEXTS:
                for label, text in t.context.items():
                    print(f"  {label}: {text[:300]}")
        if not args.apply or not targets:
            return 0
        clients = clients_for(cfg)
        result = asyncio.run(
            _using(
                clients,
                fill(
                    session,
                    clients.llm(LANE, session=session),
                    clients.parallel(),
                    model=model,
                    targets=targets,
                ),  # fmt: skip
            )
        )
        print(
            f"\nwritten {result.written}, rejected {dict(result.rejected)}, "
            f"failed {result.failed} (of {result.destinos} searched)"
        )
        print(
            f"next step (nothing resolved here): python scripts/editorial_resolve.py --uf {uf} "
            "(dry run), then --apply"
        )
        return 0
    finally:
        session.rollback()
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
