"""The IBGE destino in Rio for every row of the destination outbox (#176).

The editorial push creates destinations on norteia-api from ``editorial_destinations`` alone, and
the image lane only walks ``rio_records``. ``brave.shared.destino.ensure_destino`` (authoritative
IBGE source, no external call) gives each of those rows its Rio destino. It scores below the Mar
threshold, so the destination keeps travelling by the editorial outbox only.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from brave.config.settings import ScoreConfig
from brave.core.models import EditorialDestination, RioRecord
from brave.shared.destino import ensure_destino


@dataclass(frozen=True)
class UfDestinos:
    outbox: int
    missing: int  # outbox rows with no destino in Rio
    created: int
    odd_refs: tuple[str, ...]  # missing, but not "ibge:UF:IBGE": ensure_destino can't match them


def ensure_outbox_destinos(session: Session, config: ScoreConfig, uf: str) -> UfDestinos:
    """Create the missing Rio destinos of one UF's outbox. Flushes only: the caller commits
    (apply) or rolls back (dry run)."""
    in_uf = EditorialDestination.uf == uf
    outbox = session.scalar(select(func.count()).select_from(EditorialDestination).where(in_uf))
    missing = session.scalars(
        select(EditorialDestination)
        .where(
            in_uf,
            ~exists().where(
                RioRecord.canonical_key == EditorialDestination.source_ref,
                RioRecord.entity_type == "destination",
            ),
        )
        .order_by(EditorialDestination.source_ref)
    ).all()
    odd: list[str] = []
    for row in missing:
        if row.source_ref != f"ibge:{row.uf}:{row.municipio_ibge}":
            odd.append(row.source_ref)
            continue
        ensure_destino(
            session, config, ibge_code=row.municipio_ibge, nome=row.tourist_name, uf=row.uf
        )
    return UfDestinos(outbox or 0, len(missing), len(missing) - len(odd), tuple(odd))
