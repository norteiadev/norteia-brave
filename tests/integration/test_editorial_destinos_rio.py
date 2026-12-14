"""brave.domains.editorial.destinos_rio + scripts/editorial_destinos_rio.py (#176): a destination
that only exists in the editorial_destinations outbox gets its IBGE destino in Rio, so the image
lane sees it — without ever reaching Mar. The session joins an outer transaction as a SAVEPOINT:
the script's commit / rollback are real ones, and everything is undone with the test."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from brave.config.settings import AppConfig
from brave.core.models import EditorialDestination, MarRecord, NascenteRecord, RioRecord
from brave.tasks import pipeline

pytestmark = pytest.mark.integration

UF = "ZR"  # synthetic: no real row, and no other test file, shares it
NEW, SEEN = f"ibge:{UF}:9970001", f"ibge:{UF}:9970002"
_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "editorial_destinos_rio.py"


def _outbox(ref: str, name: str) -> EditorialDestination:
    return EditorialDestination(
        source_ref=ref,
        uf=UF,
        municipio_ibge=ref.rsplit(":", 1)[-1],
        tourist_name=name,
        fields={"offer_type": "main"},
    )


@pytest.fixture
def h(db_engine, monkeypatch):
    conn = db_engine.connect()
    outer = conn.begin()

    def new_session() -> Session:
        return Session(bind=conn, join_transaction_mode="create_savepoint")

    monkeypatch.setattr(pipeline, "_get_session", lambda: (new_session(), db_engine))
    monkeypatch.setattr(pipeline, "_load_config", lambda s: AppConfig())
    session = new_session()
    session.add_all([_outbox(NEW, "Vila Nova"), _outbox(SEEN, "Vila Velha")])
    session.commit()
    yield session
    session.close()
    outer.rollback()
    conn.close()


def _cli():
    spec = importlib.util.spec_from_file_location("editorial_destinos_rio_script", _SCRIPT)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    return cli


def _destinos(session: Session) -> dict[str, RioRecord]:
    session.expire_all()
    return {
        r.canonical_key: r
        for r in session.scalars(
            select(RioRecord).where(RioRecord.uf == UF, RioRecord.entity_type == "destination")
        )
    }


def _count(session: Session, model: type) -> int:
    return session.scalar(select(func.count()).select_from(model).where(model.uf == UF)) or 0


def test_apply_creates_the_missing_destinos_once(h, capsys) -> None:
    cli = _cli()

    assert cli.main(["--uf", UF.lower(), "--apply"]) == 0

    rows = _destinos(h)
    assert set(rows) == {NEW, SEEN}
    assert rows[NEW].municipio_id == "9970001"
    assert rows[NEW].normalized["name"] == "Vila Nova"
    assert f"{UF}: 2 no outbox, 2 sem Rio, 2 criados" in capsys.readouterr().out

    assert cli.main(["--uf", UF, "--apply"]) == 0

    assert _count(h, NascenteRecord) == 2
    assert f"{UF}: 2 no outbox, 0 sem Rio, 0 criados" in capsys.readouterr().out


def test_dry_run_writes_nothing(h, capsys) -> None:
    assert _cli().main(["--uf", UF]) == 0

    out = capsys.readouterr().out
    assert "DRY RUN" in out and f"{UF}: 2 no outbox, 2 sem Rio, 2 seriam criados" in out
    assert _destinos(h) == {}
    assert _count(h, NascenteRecord) == 0


def test_all_walks_every_uf_of_the_outbox(h, capsys) -> None:
    assert _cli().main(["--all", "--apply"]) == 0

    assert set(_destinos(h)) == {NEW, SEEN}
    assert f"{UF}: 2 no outbox, 2 sem Rio, 2 criados" in capsys.readouterr().out


def test_the_new_destino_is_an_image_candidate_and_never_reaches_mar(h) -> None:
    assert _cli().main(["--uf", UF, "--apply"]) == 0

    candidates = h.scalars(
        select(RioRecord.canonical_key).where(*pipeline.images_candidates(UF, "destination"))
    ).all()
    assert set(candidates) == {NEW, SEEN}
    # IBGE origem=100 / completude=40 stays below the Mar threshold: no Mar row, so neither
    # publish() nor the republish beat has anything to send for it.
    assert {r.routing for r in _destinos(h).values()} == {"dlq"}
    keys = h.scalars(select(MarRecord.source_ref).where(MarRecord.source_ref.in_([NEW, SEEN])))
    assert keys.all() == []


def test_an_outbox_ref_that_is_not_the_ibge_destino_is_reported_not_created(h, capsys) -> None:
    odd = _outbox(f"mtur:{UF}:9970003", "Vila Torta")
    odd.municipio_ibge = "9970003"
    h.add(odd)
    h.commit()

    assert _cli().main(["--uf", UF, "--apply"]) == 0

    assert set(_destinos(h)) == {NEW, SEEN}
    out = capsys.readouterr().out
    assert f"{UF}: 3 no outbox, 3 sem Rio, 2 criados, 1 fora do padrão" in out
    assert f"mtur:{UF}:9970003" in out
