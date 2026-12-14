"""Município × Google address check on TA atrativos (issue #187), against Postgres.

Seam: PlacesEnrichmentAgent.run() with a fake Places client; observed on the Rio row, the Mar
push payload and the Painel's audit. Rows roll back with db_session; IBGE codes are fake (99…)
so leftovers of other runs cannot collide.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from brave.config.settings import ScoreConfig
from brave.core.mar.service import build_push_payload, upsert_mar_snapshot
from brave.core.models import AuditLog, Municipio, RecordEvent, RioRecord
from brave.core.nascente.service import store_raw
from brave.core.rio.routing import process_nascente_record
from brave.domains.places.places_enrichment import PlacesEnrichmentAgent
from tests.fakes.fake_llm import FakeLLMClient
from tests.fakes.fake_places import FakePlacesClient

pytestmark = pytest.mark.integration

_UF = "MS"
_X, _Y = "9900001", "9900002"  # where TA grouped the card × where its address is


@pytest.fixture
def db(db_session):
    db_session.add(Municipio(ibge_code=_X, nome="Corumbá T", uf=_UF, lat=-19.0, lng=-57.6))
    db_session.add(Municipio(ibge_code=_Y, nome="Campo Grande T", uf=_UF, lat=-20.4, lng=-54.6))
    db_session.flush()
    return db_session


def _payload(ref: str, **extra) -> dict:
    return {
        "name": "Eco Park",
        "uf": _UF,
        "municipio_id": _X,
        "canonical": {"municipio": "Corumbá T"},
        "category": "Parques",
        "lat": -20.45,
        "lng": -54.62,
        "origem_value": 100.0,
        "completude_value": 100.0,
        "corroboracao_value": 100.0,
        "atualidade_value": 100.0,
        "validacao_humana_value": 100.0,
        "review_count": 30,
        "parent_rio_id": str(uuid.uuid4()),
        "parent_source_ref": f"ibge:{_UF}:{_X}",
        "locationId": ref,
        **extra,
    }


def _ta(db, **normalized) -> RioRecord:
    ref = f"tripadvisor:attraction:m{uuid.uuid4().hex[:10]}"
    nascente = store_raw(db, "tripadvisor", ref, "attraction", _UF, _payload(ref))
    db.flush()
    rio = process_nascente_record(db, nascente, ScoreConfig())
    rio.normalized = {**(rio.normalized or {}), **normalized}
    db.flush()
    return rio


def _google(**over) -> dict:
    """place_details() as the real client shapes it."""
    return {
        "place_id": "ChIJeco",
        "name": "Eco Park",
        "business_status": "OPERATIONAL",
        "weekday_text": ["segunda-feira: 08:00–17:00"],
        "reviews": [],
        "types": ["park", "tourist_attraction"],
        "location": {"lat": -20.45, "lng": -54.62},
        "municipio_nome": "Campo Grande T",
        "municipio_ibge": _Y,
        "uf_short": _UF,
        "municipio_from_locality": False,
        "distrito_hint": "",
        **over,
    }


async def _enrich(db, rio: RioRecord, **google) -> None:
    rio.normalized = {**(rio.normalized or {}), "place_id_cache": "ChIJeco"}
    db.flush()
    client = FakePlacesClient(fixture_details={"ChIJeco": _google(**google)})
    agent = PlacesEnrichmentAgent(client, db, ScoreConfig(), description_enabled=False)
    await agent.run(rio, refresh=True)
    db.flush()
    db.expire_all()


async def test_unambiguous_google_address_moves_the_atrativo(db):
    rio = _ta(db)

    await _enrich(db, rio)

    n = rio.normalized
    assert rio.municipio_id == _Y
    assert (n["municipio"], n["municipio_id"]) == ("Campo Grande T", _Y)
    destino = db.scalars(
        select(RioRecord).where(RioRecord.canonical_key == f"ibge:{_UF}:{_Y}")
    ).one()
    assert (n["parent_source_ref"], n["parent_rio_id"]) == (f"ibge:{_UF}:{_Y}", str(destino.id))
    assert n["google_municipio_ibge"] == _Y
    assert (n["municipio_endereco"]["de"], n["municipio_endereco"]["para"]) == (_X, _Y)
    assert n.get("municipio_revisar") is None

    mar = upsert_mar_snapshot(db, rio)
    payload = build_push_payload(mar, rio)
    assert mar.canonical["municipio_id"] == _Y
    assert payload["municipio_ibge"] == _Y
    assert payload["destino"]["source_ref"] == f"ibge:{_UF}:{_Y}"
    assert not {"google_municipio_ibge", "municipio_endereco"} & set(mar.canonical)

    audit = db.scalars(
        select(AuditLog).where(AuditLog.record_id == rio.id, AuditLog.actor == "municipio_endereco")
    ).one()
    assert audit.before_state["municipio_id"] == _X
    assert audit.after_state["municipio_id"] == _Y


async def test_steward_municipio_is_never_changed_by_the_check(db):
    mark = {"municipio_id": _X, "at": "2026-12-05T00:00:00+00:00"}
    rio = _ta(db, municipio_steward=mark)

    await _enrich(db, rio)
    nascente = store_raw(
        db,
        "tripadvisor",
        rio.canonical_key,
        "attraction",
        _UF,
        _payload(rio.canonical_key, municipio_id=_Y, review_count=31),
    )
    db.flush()
    process_nascente_record(db, nascente, ScoreConfig())
    db.flush()
    db.expire_all()

    assert rio.municipio_id == _X
    assert rio.normalized["municipio_id"] == _X
    assert rio.normalized["municipio_steward"] == mark
    assert rio.normalized.get("municipio_revisar") is None


@pytest.mark.parametrize(
    ("google", "motivo", "code"),
    [
        ({"municipio_from_locality": True}, "so_localidade", _Y),
        ({"uf_short": "MT", "municipio_ibge": "9900009"}, "outra_uf", "9900009"),
        ({"municipio_ibge": "", "municipio_nome": "Vila Sem Código"}, "nao_resolvido", None),
        ({"uf_short": ""}, "nao_resolvido", _Y),
    ],
)
async def test_doubtful_address_flags_for_the_steward_and_does_not_move(db, google, motivo, code):
    rio = _ta(db)

    await _enrich(db, rio, **google)
    await _enrich(db, rio, **google)

    n = rio.normalized
    assert rio.municipio_id == _X and n["municipio_id"] == _X
    assert n["municipio_revisar"]["motivo"] == motivo
    assert n["municipio_revisar"]["google_municipio_ibge"] == code
    assert n.get("municipio_endereco") is None
    events = db.scalars(
        select(RecordEvent).where(
            RecordEvent.source_ref == rio.canonical_key, RecordEvent.stage == "municipio_endereco"
        )
    ).all()
    assert len(events) == 1  # a refresh with the same doubt does not log again

    await _enrich(db, rio, municipio_ibge=_X, municipio_nome="Corumbá T")

    assert rio.normalized["municipio_revisar"] is None  # Google agrees now


async def test_resweep_does_not_undo_an_automatic_move(db):
    rio = _ta(db)
    await _enrich(db, rio)
    ref = rio.canonical_key

    # TA's geo catches up with the address, then drifts back to the old grouping.
    agreeing = _payload(ref, municipio_id=_Y, review_count=31, parent_source_ref=f"ibge:{_UF}:{_Y}")
    for payload in (agreeing, _payload(ref, review_count=32)):
        nascente = store_raw(db, "tripadvisor", ref, "attraction", _UF, payload)
        db.flush()
        process_nascente_record(db, nascente, ScoreConfig())
        db.flush()
    db.expire_all()

    assert rio.municipio_id == _Y
    assert rio.normalized["municipio_id"] == _Y
    assert rio.normalized["parent_source_ref"] == f"ibge:{_UF}:{_Y}"


async def test_description_of_a_moved_atrativo_is_written_for_the_new_municipio(db):
    rio = _ta(db, distrito_name="Albuquerque T", distrito_municipio_ibge=_X)
    rio.normalized = {**rio.normalized, "place_id_cache": "ChIJeco"}
    db.flush()
    client = FakePlacesClient(fixture_details={"ChIJeco": _google()})
    agent = PlacesEnrichmentAgent(client, db, ScoreConfig(), llm_client=FakeLLMClient())
    agent.write_description = AsyncMock(return_value=(None, None, True))

    await agent.run(rio, refresh=True)

    _, municipio, _, _, local = agent.write_description.await_args.args
    assert (municipio, local) == ("Campo Grande T", "")
