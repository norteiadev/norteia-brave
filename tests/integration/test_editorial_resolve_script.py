"""scripts/editorial_resolve.py: the explicit resolve step. The dry run (default) resolves inside
the session's transaction, prints the destination outbox diff and rolls back; --apply commits.
A real session of the test base (no SAVEPOINT fixture): a commit here would really persist, so
the dry-run test proves nothing does. UF "ZY"; the finally cleans the test base."""

from __future__ import annotations

import importlib.util
import uuid
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from brave.config.settings import AppConfig
from brave.core.models import EditorialClaim, EditorialDestination, EditorialDocument, Municipio

pytestmark = pytest.mark.integration

UF, IBGE = "ZY", "9980001"
URL = f"mtur://destinos_seed/{IBGE}"
_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "editorial_resolve.py"


def _cli():
    spec = importlib.util.spec_from_file_location("editorial_resolve_script", _SCRIPT)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    return cli


@pytest.fixture
def real(db_engine, monkeypatch):
    """A real session with a destination claim of UF ZY flushed (not committed), wired into the
    script; the test base is cleaned afterwards whatever happened."""
    cli = _cli()  # before any write: a missing script must not leave a transaction open
    s = Session(bind=db_engine)
    try:
        s.add(Municipio(ibge_code=IBGE, nome="Pancas", uf=UF, lat=-19.2, lng=-40.8))
        s.add(
            EditorialDocument(
                url=URL,
                source="mtur",
                uf=UF,
                content_hash="zy".ljust(64, "0"),
                body_text="{}",
                published_time=date(2026, 4, 9),
                kml_points=[],
                extracted_at=datetime.now(UTC),
            )  # fmt: skip
        )
        s.flush()
        for field, value in (("offer_type", "main"), ("estimated_hotel_capacity", 46)):
            s.add(
                EditorialClaim(
                    id=uuid.uuid4(),
                    document_url=URL,
                    source="mtur",
                    entity_kind="destino",
                    entity_name="Pancas",
                    municipio_text="Pancas",
                    canonical_key=IBGE,
                    match_method="direct",
                    field=field,
                    value=value,
                    stability="estavel",
                    evidence="x",
                    published_time=date(2026, 4, 9),
                    status="matched",
                )  # fmt: skip
            )
        s.flush()
        monkeypatch.setattr(cli, "_get_session", lambda: (s, None))
        monkeypatch.setattr(cli, "_effective_config", lambda session: AppConfig())
        yield cli
    finally:
        s.rollback()
        s.close()
        with db_engine.begin() as conn:
            conn.execute(delete(EditorialDestination).where(EditorialDestination.uf == UF))
            conn.execute(delete(EditorialClaim).where(EditorialClaim.document_url == URL))
            conn.execute(delete(EditorialDocument).where(EditorialDocument.uf == UF))
            conn.execute(delete(Municipio).where(Municipio.uf == UF))


def _outbox(db_engine):
    with db_engine.connect() as conn:
        return conn.execute(
            select(EditorialDestination.source_ref, EditorialDestination.fields).where(
                EditorialDestination.uf == UF
            )
        ).all()


def test_the_dry_run_prints_the_outbox_diff_and_persists_nothing(real, db_engine, capsys) -> None:
    assert real.main(["--uf", "zy"]) == 0

    out = capsys.readouterr().out
    assert "DRY RUN (nothing written)" in out
    assert "1 destination rows would change: 1 new, 0 changed, 0 emptied" in out
    assert "+ ibge:ZY:9980001 Pancas: estimated_hotel_capacity, offer_type" in out
    assert _outbox(db_engine) == []  # nothing committed, from another connection


def test_apply_commits_the_resolution(real, db_engine, capsys) -> None:
    assert real.main(["--uf", "ZY", "--apply"]) == 0

    assert "APPLY" in capsys.readouterr().out
    assert _outbox(db_engine) == [
        ("ibge:ZY:9980001", {"offer_type": "main", "estimated_hotel_capacity": 46})
    ]
