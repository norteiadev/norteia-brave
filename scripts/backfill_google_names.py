"""AJ-17: re-fetch Google's pt-BR name for atrativos published with an English/unaccented name.

TripAdvisor gives an English name to a location with no Portuguese one ("Juscelino
Kubitschek Bridge"). PlacesEnrichmentAgent now keeps Google's pt-BR name (``google_name``)
and the Mar snapshot publishes it (display_name), but records enriched before the fix
have none. This runs the normal refresh_places step (one Place Details per record, off
place_id_cache) on the published atrativos whose name looks like the leak, which writes
google_name, supersedes the Mar row and dispatches publish_mar.

Usage (worker container, which has the keys and RUN_REAL_EXTERNALS):
    python scripts/backfill_google_names.py            # dry run: candidates + a sample
    python scripts/backfill_google_names.py --apply
"""

from __future__ import annotations

import asyncio
import os
import sys

from sqlalchemy import text

from brave.clients.factory import clients_for
from brave.core.models import RioRecord
from brave.tasks.pipeline import (
    _PLACES_REFRESH_KEY_ENV,
    _enrich_agent,
    _enrich_ctx,
    _get_session,
    _refresh_one,
    _using,
)

# English generic word (as display_name), or a word that has an accent in Portuguese
# written without one in a name with no accent at all ("Belem do Para").
_CANDIDATES = text(r"""
    SELECT r.id, m.canonical->>'name'
    FROM mar_records m JOIN rio_records r ON r.id = m.rio_id
    WHERE m.superseded_by_id IS NULL AND m.retracted_at IS NULL
      AND m.entity_type = 'attraction'
      AND r.normalized->>'place_id_cache' IS NOT NULL
      AND r.normalized->>'google_name' IS NULL
      AND (
        m.canonical->>'name' ~* '\m(beach|waterfalls?|falls|bridge|museum|church|cathedral|chapel|basilica|sanctuary|shrine|archdiocese|convent|monastery|square|gardens?|hill|fort|fortress|lake|lagoon|island|market|palace|theater|theatre|monument|statue|viewpoint|lookout|forest|tower|river|cave|dunes|trail|mountain|peak|bay|lighthouse|stadium|street|of|the)\M'
        OR (m.canonical->>'name' !~ '[^[:ascii:]]' AND m.canonical->>'name' ~* '\m(sao|joao|jose|conceicao|aguas|agua|belem|para|praca|pocos|vitoria|iguacu|parana|goias|maranhao|piaui|ceara|amapa|santuario|coracao|tres|ribeirao|capao|mae|historico|historica|publico|publica|artesao|estacao|sitio|cafe|acude|pocao|graca|gloria|nazare|antonio|candido)\M')
      )
    ORDER BY m.canonical->>'name'
""")


def main(argv: list[str]) -> None:
    apply = "--apply" in argv
    session, _ = _get_session()
    try:
        rows = session.execute(_CANDIDATES).all()
        print(f"candidates: {len(rows)}")
        for _rid, name in rows[:20]:
            print(f"  {name}")
        if not apply:
            return
        ctx = _enrich_ctx(session)
        key_env = (
            _PLACES_REFRESH_KEY_ENV
            if os.environ.get(_PLACES_REFRESH_KEY_ENV)
            else "BRAVE_PLACES_API_KEY"
        )
        done = 0
        for rio_id, name in rows:

            def run(rio: RioRecord) -> object:
                clients = clients_for(
                    ctx.effective, ibge_lookup=ctx.ibge_lookup, places_api_key_env=key_env
                )
                agent = _enrich_agent(session, ctx, clients, str(rio.id))
                return _using(clients, agent.run(rio, refresh=True))

            done += asyncio.run(_refresh_one(session, rio_id, run))
            rio = session.get(RioRecord, rio_id)
            print(f"  {name} → google_name={(rio.normalized or {}).get('google_name')}")
        print(f"refreshed: {done}/{len(rows)}")
    finally:
        session.close()


if __name__ == "__main__":
    main(sys.argv[1:])
