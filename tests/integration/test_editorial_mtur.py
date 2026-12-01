"""Editorial source ``mtur`` against the test DB (SAVEPOINT, rolled back): the resolver's
per-source precedence, the age exemption, and the destination payload. UF "ZZ"."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime

import pytest
from sqlalchemy.orm import Session

from brave.core.mar.publication import editorial_destination_payload
from brave.core.models import (
    EditorialClaim,
    EditorialDestination,
    EditorialDocument,
    Municipio,
    NascenteRecord,
    RioRecord,
)
from brave.domains.editorial.resolver import resolve_uf

pytestmark = pytest.mark.integration

UF = "ZZ"
IBGE = "9990001"
TODAY = date(2027, 1, 10)
OLD, NEW = date(2025, 12, 4), date(2026, 11, 24)


@pytest.fixture
def session(db_engine):
    conn = db_engine.connect()
    outer = conn.begin()
    s = Session(bind=conn, join_transaction_mode="create_savepoint")
    try:
        yield s
    finally:
        s.close()
        outer.rollback()
        conn.close()


def _doc(s, source, url, published):
    d = EditorialDocument(
        url=url, source=source, uf=UF, content_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        body_text="x", published_time=published, kml_points=[], extracted_at=datetime.now(UTC),
    )  # fmt: skip
    s.add(d)
    s.flush()
    return d


def _claim(s, d, kind, field, value, *, key=None, status="matched", direct=True, name="Pancas"):
    c = EditorialClaim(
        id=uuid.uuid4(), document_url=d.url, source=d.source, entity_kind=kind, entity_name=name,
        municipio_text="Pancas", canonical_key=key, match_method="direct" if direct else None,
        field=field, value=value, stability="estavel", evidence="x",
        published_time=d.published_time, status=status,
    )  # fmt: skip
    s.add(c)
    s.flush()
    return c


def _municipio(s):
    s.add(Municipio(ibge_code=IBGE, nome="Pancas", uf=UF, lat=-19.2, lng=-40.8))
    s.flush()


def _attraction(s, key="ta:1", name="Pedra do Frade"):
    n = NascenteRecord(
        id=uuid.uuid4(), source="t", source_ref=key, entity_type="attraction", uf=UF,
        payload={}, content_hash=f"h:{key}", version=1,
    )  # fmt: skip
    s.add(n)
    s.flush()
    r = RioRecord(
        nascente_id=n.id, canonical_key=key, entity_type="attraction", uf=UF, municipio_id=IBGE,
        routing="mar", score=80,
        normalized={"name": name, "municipio": "Pancas", "lat": -19.2, "lon": -40.8},
    )  # fmt: skip
    s.add(r)
    s.flush()
    return r


def test_on_a_destination_mtur_wins_over_a_newer_web_claim_column_by_column(session) -> None:
    _municipio(session)
    mtur = _doc(session, "mtur", f"mtur://relatorio_raw/{IBGE}", OLD)
    web = _doc(session, "web_parallel", "web://parallel/x", NEW)
    for d, text in ((mtur, "Via Mtur."), (web, "Via web.")):
        _claim(session, d, "destino", "how_to_get_there", text, key=IBGE)
    _claim(session, web, "destino", "tips", "Dica da web.", key=IBGE)  # mtur has no tips

    resolve_uf(session, UF, today=TODAY)

    fields = session.get(EditorialDestination, f"ibge:{UF}:{IBGE}").fields
    assert fields == {"how_to_get_there": "Via Mtur.", "tips": "Dica da web."}


def test_within_mtur_the_newest_claim_wins_then_the_url(session) -> None:
    _municipio(session)
    a = _doc(session, "mtur", f"mtur://a/{IBGE}", date(2025, 9, 30))
    b = _doc(session, "mtur", f"mtur://b/{IBGE}", date(2025, 12, 4))
    c = _doc(session, "mtur", f"mtur://c/{IBGE}", date(2025, 12, 4))
    for d, text in ((a, "A"), (b, "B"), (c, "C")):
        _claim(session, d, "destino", "description", text, key=IBGE)
    resolve_uf(session, UF, today=TODAY)
    assert session.get(EditorialDestination, f"ibge:{UF}:{IBGE}").fields == {"description": "C"}


def test_on_an_attraction_the_most_recent_claim_wins_whatever_the_source(session) -> None:
    r = _attraction(session)
    mtur = _doc(session, "mtur", "mtur://victor-x/9990001/pedra-do-frade", NEW)
    web = _doc(session, "web_parallel", "web://parallel/ta:1", date(2026, 12, 1))
    _claim(session, mtur, "atrativo", "tips", "Dica do Mtur.", key=None, status="unmatched",
           direct=False, name="Pedra do Frade")  # fmt: skip
    _claim(session, web, "atrativo", "tips", "Dica da web.", key="ta:1", name="Pedra do Frade")
    resolve_uf(session, UF, today=TODAY)
    session.refresh(r)
    assert r.normalized["editorial"] == {"tips": "Dica da web."}

    # the Mtur one is the newer: it wins, and it was matched to the Mar record by name + município
    mtur.published_time = date(2026, 12, 15)
    for c in session.query(EditorialClaim).filter_by(source="mtur"):
        c.published_time = mtur.published_time
    session.flush()
    resolve_uf(session, UF, today=TODAY)
    session.refresh(r)
    assert r.normalized["editorial"] == {"tips": "Dica do Mtur."}
    matched = session.query(EditorialClaim).filter_by(source="mtur").one()
    assert (matched.status, matched.canonical_key, matched.match_method) == (
        "matched", "ta:1", "name_municipio",
    )  # fmt: skip


def test_a_mtur_destination_claim_is_never_sent_to_the_web_check_for_age(session) -> None:
    _municipio(session)
    mtur = _doc(session, "mtur", f"mtur://relatorio_raw/{IBGE}", OLD)  # > 1 year before TODAY
    web = _doc(session, "web_parallel", "web://parallel/y", OLD)
    # a destination claim to be matched by the municipality name (not "direct") of each source
    m = _claim(session, mtur, "destino", "connectivity_level", "Telefonia: Boa",
               status="unmatched", direct=False)  # fmt: skip
    w = _claim(session, web, "destino", "connectivity_level", "Telefonia: Ruim",
               status="unmatched", direct=False)  # fmt: skip
    resolve_uf(session, UF, today=TODAY)
    assert (m.status, w.status) == ("matched", "pending_validation")


def test_a_mtur_attraction_claim_keeps_the_age_rule(session) -> None:
    _attraction(session)
    d = _doc(session, "mtur", "mtur://victor-x/9990001/pedra-do-frade", OLD)
    c = _claim(session, d, "atrativo", "how_to_get_there", "Pela BR-101.", key=None,
               status="unmatched", direct=False, name="Pedra do Frade")  # fmt: skip
    resolve_uf(session, UF, today=TODAY)
    assert c.status == "pending_validation"


def test_the_destination_payload_carries_every_column_the_api_accepts_within_its_limits(
    session,
) -> None:
    _municipio(session)
    d = _doc(session, "mtur", f"mtur://destinos_seed/{IBGE}", OLD)
    copy = _doc(session, "copy_destino", f"copy://destino/{IBGE}", NEW)
    values = {
        "offer_type": "main",
        "latitude": -19.2201,
        "longitude": -40.8493,
        "seasonality": ["Janeiro", "Julho"],
        "connectivity_level": "Telefonia: Boa; Internet: Regular",
        "estimated_hotel_capacity": 46,
    }
    for field, value in values.items():
        _claim(session, d, "destino", field, value, key=IBGE)
    _claim(session, d, "destino", "mtur_description", "Texto cru do Mtur.", key=IBGE)
    _claim(session, copy, "destino", "description", "Pancas guarda serras e café.", key=IBGE)
    values["description"] = "Pancas guarda serras e café."
    resolve_uf(session, UF, today=TODAY)

    payload = editorial_destination_payload(session.get(EditorialDestination, f"ibge:{UF}:{IBGE}"))
    assert payload == {
        "source_ref": f"ibge:{UF}:{IBGE}", "source": "ibge", "tourist_name": "Pancas",
        "municipio_ibge": IBGE, **values,
    }  # fmt: skip
    assert payload["offer_type"] in {"main", "complementary", "support"}
    assert -90 <= payload["latitude"] <= 90 and -180 <= payload["longitude"] <= 180
    assert len(payload["connectivity_level"]) <= 50 and isinstance(
        payload["estimated_hotel_capacity"], int
    )


def test_on_a_destination_copy_destino_wins_over_mtur_and_mtur_over_the_rest(session) -> None:
    """Precedence per column on a destination: copy_destino > mtur > any other source, however
    old; within one source the most recent post, then the URL."""
    _municipio(session)
    copy = _doc(session, "copy_destino", f"copy://destino/{IBGE}", date(2025, 1, 1))
    mtur = _doc(session, "mtur", f"mtur://destinos_seed/{IBGE}", OLD)
    web = _doc(session, "web_parallel", "web://parallel/z", NEW)
    for d, text in ((copy, "Da Norteia."), (mtur, "Do Mtur."), (web, "Da web.")):
        _claim(session, d, "destino", "description", text, key=IBGE)
    for d, text in ((mtur, "Do Mtur."), (web, "Da web.")):
        _claim(session, d, "destino", "tips", text, key=IBGE)
    _claim(session, web, "destino", "pace_profile", "lento", key=IBGE)

    resolve_uf(session, UF, today=TODAY)

    assert session.get(EditorialDestination, f"ibge:{UF}:{IBGE}").fields == {
        "description": "Da Norteia.",
        "tips": "Do Mtur.",
        "pace_profile": "lento",
    }
