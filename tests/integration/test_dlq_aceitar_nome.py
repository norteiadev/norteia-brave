"""AJ-17 steward routes over an atrativo held as ``nome_em_ingles``.

PATCH /api/v1/dlq/{id}/aceitar-nome accepts the name as is and re-routes. A single-record
human promotion (/validate) accepts it too; a UF-wide batch never does.
"""

from __future__ import annotations

import os
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from brave.api.deps import get_publish_enqueue
from brave.core.models import AuditLog, MarRecord, NascenteRecord, RioRecord

os.environ.setdefault(
    "BRAVE_DB_URL",
    "postgresql+psycopg://brave:brave@localhost:5432/norteia_brave_test",
)
DASHBOARD_BEARER = "test-dlq-aceitar-nome-bearer"
HEADERS = {"Authorization": f"Bearer {DASHBOARD_BEARER}"}
# A UF no other test uses: validate-batch sweeps every DLQ record of it.
_UF = "ZN"
_SCORE_MAR = {
    "origem_value": 100.0,
    "completude_value": 100.0,
    "corroboracao_value": 100.0,
    "atualidade_value": 100.0,
    "category": "Parques aquáticos",
}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("BRAVE_DASHBOARD_BEARER_TOKEN", DASHBOARD_BEARER)


@pytest.fixture(autouse=True)
def _cleanup_committed_rows(db_engine):
    with db_engine.connect() as conn:
        before = {r[0] for r in conn.execute(text("SELECT id FROM rio_records"))}
    yield
    with db_engine.begin() as conn:
        new_ids = list({r[0] for r in conn.execute(text("SELECT id FROM rio_records"))} - before)
        if not new_ids:
            return
        ids = {"i": new_ids}
        nasc = [
            r[0]
            for r in conn.execute(
                text("SELECT nascente_id FROM rio_records WHERE id = ANY(:i)"), ids
            )
        ]
        for stmt in (
            "DELETE FROM audit_log WHERE record_id = ANY(:i)",
            "DELETE FROM record_events WHERE rio_id = ANY(:i)",
            "DELETE FROM mar_records WHERE rio_id = ANY(:i)",
            "DELETE FROM rio_records WHERE id = ANY(:i)",
        ):
            conn.execute(text(stmt), ids)
        conn.execute(text("DELETE FROM nascente_records WHERE id = ANY(:i)"), {"i": nasc})


@pytest.fixture
def enqueued() -> list[str]:
    return []


@pytest.fixture
def client(enqueued):
    from brave.api.main import app

    app.dependency_overrides[get_publish_enqueue] = lambda: enqueued.append
    yield TestClient(app)
    app.dependency_overrides.pop(get_publish_enqueue, None)


def _atrativo(
    db_session, *, routing: str = "dlq", reason: str | None = "nome_em_ingles", **normalized
) -> RioRecord:
    src = f"tripadvisor:attraction:{uuid.uuid4().hex}"
    nascente = NascenteRecord(
        id=uuid.uuid4(),
        source="tripadvisor",
        source_ref=src,
        entity_type="attraction",
        uf=_UF,
        payload={"name": "Beach Park"},
        content_hash=f"hash:{src}",
        version=1,
    )
    db_session.add(nascente)
    db_session.flush()
    rio = RioRecord(
        id=uuid.uuid4(),
        nascente_id=nascente.id,
        entity_type="attraction",
        uf=_UF,
        routing=routing,
        dlq_reason=reason,
        canonical_key=src,
        score=85.0,
        normalized={**_SCORE_MAR, "name": "Beach Park", **normalized},
    )
    db_session.add(rio)
    db_session.commit()
    return rio


def _published(db_session, rio) -> RioRecord:
    """Give ``rio`` the active Mar row of a record that already reached Mar."""
    from brave.core.mar.service import upsert_mar_snapshot

    upsert_mar_snapshot(db_session, rio)
    db_session.commit()
    return rio


def _accept(client, rio):
    return client.patch(f"/api/v1/dlq/{rio.id}/aceitar-nome", headers=HEADERS)


def _audit(db_session, rio, action: str) -> AuditLog | None:
    return db_session.scalar(
        select(AuditLog).where(AuditLog.record_id == rio.id, AuditLog.action == action)
    )


@pytest.mark.integration
def test_accept_records_the_name_audits_and_leaves_the_dlq(client, db_session, enqueued) -> None:
    rio = _published(db_session, _atrativo(db_session))  # was in Mar before the gate

    r = _accept(client, rio)

    assert r.status_code == 200, r.text
    assert r.json() == {
        "status": "ok",
        "rio_id": str(rio.id),
        "routing": "mar",
        "dlq_reason": None,
        "in_mar": True,
        "push_queued": True,
    }
    assert enqueued == [str(rio.id)]
    db_session.expire_all()
    assert rio.normalized["nome_aceito"] == "Beach Park"
    assert (rio.routing, rio.dlq_reason) == ("mar", None)
    audit = _audit(db_session, rio, "dlq_name_accepted")
    assert audit is not None and audit.actor == "steward"
    assert audit.before_state["dlq_reason"] == "nome_em_ingles"
    assert audit.after_state == {"routing": "mar", "dlq_reason": None, "nome_aceito": "Beach Park"}


@pytest.mark.integration
def test_accept_of_a_never_published_record_queues_nothing(client, db_session, enqueued) -> None:
    """No Mar row: a publish would be a no-op, so the response must not claim one."""
    rio = _atrativo(db_session)

    r = _accept(client, rio)

    assert r.status_code == 200, r.text
    assert (r.json()["routing"], r.json()["in_mar"], r.json()["push_queued"]) == (
        "mar",
        False,
        False,
    )
    assert enqueued == []


@pytest.mark.integration
def test_accept_keeps_a_record_in_dlq_when_the_score_no_longer_allows(
    client, db_session, enqueued
) -> None:
    rio = _atrativo(db_session, origem_value=0.0, completude_value=0.0)

    r = _accept(client, rio)

    assert r.status_code == 200, r.text
    assert r.json()["routing"] == "dlq" and r.json()["dlq_reason"].startswith("score=")
    assert r.json()["push_queued"] is False and enqueued == []
    db_session.expire_all()
    assert rio.normalized["nome_aceito"] == "Beach Park"


@pytest.mark.integration
@pytest.mark.parametrize(
    ("routing", "reason"),
    [("dlq", "no_recent_reviews"), ("mar", None), ("descarte", "nome_em_ingles")],
)
def test_accept_outside_the_name_review_is_422(client, db_session, routing, reason) -> None:
    rio = _atrativo(db_session, routing=routing, reason=reason)

    r = _accept(client, rio)

    assert r.status_code == 422, r.text
    assert r.json()["detail"] == "not_in_name_review"
    db_session.expire_all()
    assert "nome_aceito" not in rio.normalized
    assert (rio.routing, rio.dlq_reason) == (routing, reason)


@pytest.mark.integration
def test_accept_unknown_record_is_404_and_needs_auth(client) -> None:
    url = f"/api/v1/dlq/{uuid.uuid4()}/aceitar-nome"

    assert client.patch(url, headers=HEADERS).status_code == 404
    assert client.patch(url).status_code == 401


@pytest.mark.integration
def test_validating_the_record_promotes_it_and_accepts_the_name(
    client, db_session, enqueued
) -> None:
    rio = _atrativo(db_session)

    r = client.patch(f"/api/v1/dlq/{rio.id}/validate", headers=HEADERS)

    assert r.status_code == 202, r.text
    assert r.json()["routing"] == "mar" and enqueued == [str(rio.id)]
    db_session.expire_all()
    assert rio.normalized["nome_aceito"] == "Beach Park"
    mar = db_session.scalar(select(MarRecord).where(MarRecord.rio_id == rio.id))
    assert mar.canonical["name"] == "Beach Park" and "nome_aceito" not in mar.canonical


@pytest.mark.integration
def test_batch_validate_never_accepts_an_english_name(client, db_session, enqueued) -> None:
    rio = _atrativo(db_session)

    r = client.post(f"/api/v1/dlq/validate-batch?uf={_UF}&entity_type=attraction", headers=HEADERS)

    assert r.status_code == 202, r.text
    assert enqueued == []
    db_session.expire_all()
    assert "nome_aceito" not in rio.normalized
    assert (rio.routing, rio.dlq_reason) == ("dlq", "nome_em_ingles")
    assert db_session.scalar(select(MarRecord).where(MarRecord.rio_id == rio.id)) is None
