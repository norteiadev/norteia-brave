"""``mtur_seed.import_dir`` against the test DB (SAVEPOINT, rolled back): the spreadsheets become
documents + versions + claims of the source ``mtur``; idempotent; nothing is ever deleted.
Fixtures are tiny xlsx written here, never the real files. UF "ZZ"."""

from __future__ import annotations

import os
import struct
import uuid
from datetime import date, datetime
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from brave.core.models import (
    EditorialClaim,
    EditorialDestination,
    EditorialDocument,
    EditorialDocumentVersion,
    Municipio,
    NascenteRecord,
    RioRecord,
)
from brave.domains.editorial import mtur_seed
from brave.domains.editorial.resolver import resolve_uf
from tests.fakes.xlsx import write_xlsx

pytestmark = pytest.mark.integration

UF = "ZZ"
PANCAS, COLATINA = "9990001", "9990002"
ATIV_PERIOD = "Qual o período de maior fluxo turístico? (descreva os meses de Jan-Dez)."
FILE_DATE = date(2026, 4, 9)


@pytest.fixture
def session(db_engine):
    conn = db_engine.connect()
    outer = conn.begin()
    s = Session(bind=conn, join_transaction_mode="create_savepoint")
    s.add_all(
        [
            Municipio(ibge_code=PANCAS, nome="Pancas", uf=UF, lat=-19.2, lng=-40.8),
            Municipio(ibge_code=COLATINA, nome="Colatina", uf=UF, lat=-19.5, lng=-40.6),
        ]
    )
    s.flush()
    try:
        yield s
    finally:
        s.close()
        outer.rollback()
        conn.close()


def _geom(lon: float, lat: float) -> str:
    return (b"\x01" + struct.pack("<IIdd", 0x20000001, 4326, lon, lat)).hex().upper()


SEED_HEAD = ["codigo_ibge", "municipio_destino", "estado_uf", "categoria_turistica", "descricao",
             "latitude", "longitude", "geom"]  # fmt: skip
RAW_HEAD = ["UF", "Código IBGE", "Município", "Aeroporto", "Principal forma de acesso ao(s) destino(s) turístico(s)",
            "Qualidade da rede de telefonia celular", "Qualidade do fornecimento de internet"]  # fmt: skip
ATIV_HEAD = ["UF", "Município", "Nº de Leitos", ATIV_PERIOD]
VICTOR_HEAD = ["nomePrincipal", "comoChegar", "infraestrutura", "acesso", "horarioFuncionamento",
               "municipio", "uf", "ibge"]  # fmt: skip
EXPL_HEAD = ["Atração (Nome)", "Localização/Municipio", "UF", "Codigo IBGE", "Valor da entrada",
             "Infraestrutura local da atração"]  # fmt: skip


def build(root: Path, *, description="Município do interior.", beds=46) -> Path:
    """One tiny file of each kind, laid out like the real directory."""
    (root / "Verificar").mkdir(parents=True)
    (root / "Atividades Turísticas por uf - Mtur").mkdir()
    (root / "Victor").mkdir()
    seed = write_xlsx(
        root / "Destinos_mtur_seed.xlsx",
        {
            "destino_rows": [
                SEED_HEAD,
                [
                    PANCAS,
                    "Pancas",
                    UF,
                    "Oferta Principal",
                    description,
                    "-1920",
                    "-4080",
                    _geom(-40.8493, -19.2201),
                ],
                [
                    "9999999",
                    "Fantasma",
                    UF,
                    "Oferta Principal",
                    "Sem IBGE conhecido.",
                    "",
                    "",
                    _geom(-40, -19),
                ],
                [
                    COLATINA,
                    "Colatina",
                    UF,
                    "Oferta de apoio ao turismo",
                    "não encontrado",
                    "",
                    "",
                    "",
                ],
            ]
        },
    )
    write_xlsx(
        root / "Verificar" / "Relatorio_mtur_04_12_25_RAW.xlsx",
        {"Sheet1": [RAW_HEAD, [UF, PANCAS, "Pancas", "Não", "Rodovia", "Boa", "Regular"]]},
    )
    ativ = write_xlsx(
        root / "Atividades Turísticas por uf - Mtur" / "Relatorio Atividades (1).xlsx",
        {
            "Sheet1": [
                ["", "Atividades Turísticas dos municípios"],  # a title above the header
                [],
                ATIV_HEAD,
                [UF, "Pancas", beds, "janeiro a março"],
                [UF, "Lugar Que Nao Existe", 10, "julho"],
            ]
        },
    )
    write_xlsx(
        root / "Victor" / "Municipios 1 - 25.xlsx",
        {
            "Sheet1": [
                VICTOR_HEAD,
                [
                    "Pedra do Frade",
                    "Pela BR-101.",
                    "Banheiros.",
                    "Gratuito",
                    "Livre 24h",
                    "Pancas",
                    UF,
                    PANCAS,
                ],
                [
                    "Gruta Azul",
                    "não encontrado",
                    "Informação não encontrada",
                    "",
                    "",
                    "Pancas",
                    UF,
                    PANCAS,
                ],
            ]
        },
    )
    expl = write_xlsx(
        root / "Verificar" / "Explorador_Atracoes_upload.xlsx",
        {
            "Atrações": [
                EXPL_HEAD,
                ["Mirante do Sol", "Pancas", UF, "0000000", "R$ 10", "• Estacionamento"],
                [
                    "Trilha Grande",
                    "Pancas, Colatina e região",
                    UF,
                    "0000000",
                    "Gratuito",
                    "Banheiros",
                ],
                ["Lagoa Perdida", "Cidade Inexistente", UF, "0000000", "Gratuito", "Quiosque"],
            ]
        },
    )
    for path in (seed, ativ, expl):  # the files whose date is the file's own
        os.utime(path, (datetime(2026, 4, 9, 12).timestamp(),) * 2)
    return root


def counts(s) -> tuple[int, int, int]:
    return tuple(
        s.scalar(select(func.count()).select_from(t))
        for t in (EditorialDocument, EditorialDocumentVersion, EditorialClaim)
    )  # type: ignore[return-value]


def mtur_claims(s):
    return s.scalars(select(EditorialClaim).where(EditorialClaim.source == "mtur")).all()


def test_dry_run_writes_nothing_and_reports_per_file(session, tmp_path) -> None:
    before = counts(session)
    reports = mtur_seed.import_dir(session, build(tmp_path / "d"), apply=False)
    assert counts(session) == before

    by = {r.name: r for r in reports}
    seed = by["Destinos_mtur_seed.xlsx"]
    assert seed.rows == 3
    assert dict(seed.claims) == {
        "mtur_description": 1,
        "offer_type": 2,
        "latitude": 1,
        "longitude": 1,
    }  # Pancas + Colatina's category
    assert dict(seed.skipped) == {"ibge desconhecido": 1}
    ativ = by["Relatorio Atividades (1).xlsx"]
    assert ativ.rows == 2 and dict(ativ.claims) == {"seasonality": 1, "estimated_hotel_capacity": 1}
    assert ativ.no_municipio == 1  # "Lugar Que Nao Existe" is not in the municipios table
    expl = by["Explorador_Atracoes_upload.xlsx"]
    assert expl.rows == 3 and expl.no_municipio == 1  # Cidade Inexistente
    assert dict(expl.skipped) == {"mais de um município": 1}
    assert expl.claims["price"] == 1 and expl.claims["local_infrastructure"] == 1
    victor = by["Municipios 1 - 25.xlsx"]
    assert victor.rows == 2 and dict(victor.skipped) == {"sem campo aproveitável": 1}
    assert victor.new == 1 and victor.changed == victor.unchanged == 0


def test_apply_writes_document_version_and_claims_with_the_right_state(session, tmp_path) -> None:
    mtur_seed.import_dir(session, build(tmp_path / "d"), apply=True)

    docs = {
        d.url: d
        for d in session.scalars(
            select(EditorialDocument).where(EditorialDocument.source == "mtur")
        )
    }
    assert set(docs) == {
        f"mtur://destinos_seed/{PANCAS}",
        f"mtur://destinos_seed/{COLATINA}",
        f"mtur://relatorio_raw/{PANCAS}",
        f"mtur://atividades-relatorio-atividades-1/{PANCAS}",
        f"mtur://victor-municipios-1-25/{PANCAS}/pedra-do-frade",
        f"mtur://explorador/{PANCAS}/mirante-do-sol",
    }
    seed = docs[f"mtur://destinos_seed/{PANCAS}"]
    assert (seed.uf, seed.published_time, seed.kml_points) == (UF, FILE_DATE, [])
    version = session.get(EditorialDocumentVersion, seed.current_version_id)
    assert "Município do interior." in version.body_text and version.document_url == seed.url
    assert docs[f"mtur://relatorio_raw/{PANCAS}"].published_time == date(2025, 12, 4)
    assert docs[f"mtur://victor-municipios-1-25/{PANCAS}/pedra-do-frade"].published_time == date(
        2026, 4, 1
    )

    claims = {(c.document_url.split("/")[2], c.field): c for c in mtur_claims(session)}
    lat = claims[("destinos_seed", "latitude")]  # from the geom, not from the "-1920" column
    assert (lat.value, claims[("destinos_seed", "longitude")].value) == (-19.2201, -40.8493)
    assert (lat.status, lat.canonical_key, lat.match_method, lat.entity_kind) == (
        "matched", PANCAS, "direct", "destino",
    )  # fmt: skip
    assert claims[("atividades-relatorio-atividades-1", "seasonality")].value == [
        "Janeiro",
        "Fevereiro",
        "Março",
    ]
    assert claims[("atividades-relatorio-atividades-1", "estimated_hotel_capacity")].value == 46
    assert ("destinos_seed", "mtur_description") in claims
    assert len([c for c in mtur_claims(session) if "/destinos_seed/" in c.document_url]) == 5

    tips = claims[
        ("victor-municipios-1-25", "how_to_get_there")
    ]  # an attraction: waits for the matcher
    assert (tips.status, tips.canonical_key, tips.entity_name, tips.municipio_text, tips.published_time) == (
        "unmatched", None, "Pedra do Frade", "Pancas", date(2026, 4, 1),
    )  # fmt: skip
    for volatile in ("price", "free_entry", "opening_hours"):
        c = claims[("victor-municipios-1-25", volatile)]
        assert (c.status, c.stability) == ("held_volatile", "volatil")
    assert claims[("victor-municipios-1-25", "free_entry")].value is True
    assert claims[("explorador", "local_infrastructure")].value == "Estacionamento"
    assert claims[("explorador", "price")].municipio_text == "Pancas"  # resolved by name + UF


def test_a_second_identical_run_creates_nothing(session, tmp_path) -> None:
    root = build(tmp_path / "d")
    mtur_seed.import_dir(session, root, apply=True)
    first = counts(session)
    reports = mtur_seed.import_dir(session, root, apply=True)
    assert counts(session) == first
    assert all(r.new == r.changed == r.retired == 0 for r in reports)
    assert sum(r.unchanged for r in reports) == 6


def test_a_changed_row_is_a_new_version_and_the_old_claims_are_superseded_never_deleted(
    session, tmp_path
) -> None:
    mtur_seed.import_dir(session, build(tmp_path / "a"), apply=True)
    docs0, versions0, claims0 = counts(session)

    reports = mtur_seed.import_dir(
        session, build(tmp_path / "b", description="Texto novo.", beds=80), apply=True
    )
    docs1, versions1, claims1 = counts(session)
    assert docs1 == docs0 and versions1 == versions0 + 2  # the seed row and the Atividades row
    assert claims1 == claims0 + 4 + 2  # the seed row's 4 columns + the Atividades row's 2
    assert sum(r.changed for r in reports) == 2

    url = f"mtur://destinos_seed/{PANCAS}"
    seed = session.get(EditorialDocument, url)
    rows = session.scalars(select(EditorialClaim).where(EditorialClaim.document_url == url)).all()
    old = [c for c in rows if c.status == "superseded"]
    live = [c for c in rows if c.status != "superseded"]
    assert len(old) == 4 and all(
        c.superseded_at and c.superseded_from_status == "matched" for c in old
    )
    assert {c.field: c.value for c in live}["mtur_description"] == "Texto novo."
    assert {c.version_id for c in live} == {seed.current_version_id}
    assert (
        len(
            session.scalars(
                select(EditorialDocumentVersion).where(EditorialDocumentVersion.document_url == url)
            ).all()
        )
        == 2
    )


def test_a_row_that_left_the_file_is_retired_its_claims_superseded_and_the_document_kept(
    session, tmp_path
) -> None:
    mtur_seed.import_dir(session, build(tmp_path / "a"), apply=True)
    root = tmp_path / "b"
    build(root)
    write_xlsx(
        root / "Victor" / "Municipios 1 - 25.xlsx",
        {"Sheet1": [VICTOR_HEAD, ["Gruta Azul", "Por trilha.", "", "", "", "Pancas", UF, PANCAS]]},
    )  # Pedra do Frade is gone, Gruta Azul now has a field
    reports = mtur_seed.import_dir(session, root, apply=True)

    victor = next(r for r in reports if r.name == "Municipios 1 - 25.xlsx")
    assert victor.retired == 1 and victor.new == 1
    gone = f"mtur://victor-municipios-1-25/{PANCAS}/pedra-do-frade"
    assert session.get(EditorialDocument, gone) is not None  # never deleted
    statuses = set(
        session.scalars(select(EditorialClaim.status).where(EditorialClaim.document_url == gone))
    )
    assert statuses == {"superseded"}


def test_the_claims_resolve_into_the_destination_outbox_and_the_mar_attraction(
    session, tmp_path
) -> None:
    n = NascenteRecord(
        id=uuid.uuid4(), source="t", source_ref="ta:1", entity_type="attraction", uf=UF,
        payload={}, content_hash="h:ta:1", version=1,
    )  # fmt: skip
    session.add(n)
    session.flush()
    rio = RioRecord(
        nascente_id=n.id, canonical_key="ta:1", entity_type="attraction", uf=UF, municipio_id=PANCAS,
        routing="mar", score=80, normalized={"name": "Pedra do Frade", "municipio": "Pancas"},
    )  # fmt: skip
    session.add(rio)
    session.flush()

    mtur_seed.import_dir(session, build(tmp_path / "d"), apply=True)
    # the RAW report (2025-12-04) is over a year old on this date: the age rule must NOT hold the
    # destination's facts; Victor's rows (2026-04-01) are still fresh
    resolve_uf(session, UF, today=date(2027, 1, 10), sources=["mtur"])

    row = session.get(EditorialDestination, f"ibge:{UF}:{PANCAS}")
    # no description (the Mtur text is context only) and no how_to_get_there (not from the
    # questionnaire): user decisions of 2026-12-01
    assert row.fields == {
        "offer_type": "main",
        "latitude": -19.2201,
        "longitude": -40.8493,
        "connectivity_level": "Telefonia: Boa; Internet: Regular",
        "seasonality": ["Janeiro", "Fevereiro", "Março"],
        "estimated_hotel_capacity": 46,
    }  # fmt: skip
    session.refresh(rio)
    # the stable Victor columns match the Mar record by name + município and are written to it;
    # the volatile ones stay held, as for any editorial claim
    assert rio.normalized["editorial"] == {
        "how_to_get_there": "Pela BR-101.",
        "local_infrastructure": "Banheiros.",
    }
    held = {c.field for c in mtur_claims(session) if c.status == "held_volatile"}
    assert {"price", "free_entry", "opening_hours"} <= held


def test_the_summary_names_each_file_and_an_unreadable_or_unknown_one_is_not_fatal(
    session, tmp_path
) -> None:
    root = build(tmp_path / "d")
    (root / "Verificar" / "quebrado.xlsx").write_bytes(b"not a zip")
    write_xlsx(root / "outro.xlsx", {"Sheet1": [["a"], ["b"]]})  # a spreadsheet nobody asked for
    broken = root / "Victor" / "Municipios 26-75.xlsx"
    broken.write_bytes(b"PK garbage")  # a known kind, unreadable

    reports = mtur_seed.import_dir(session, root, apply=False)
    text = mtur_seed.render(reports, apply=False)

    assert text.startswith("mtur seed import — DRY RUN (nothing written)")
    assert "Destinos_mtur_seed.xlsx [destino]\n  rows read: 3" in text
    assert "outro.xlsx [ignorado]\n  not a known seed file: ignored" in text
    unreadable = next(r for r in reports if r.name == "Municipios 26-75.xlsx")
    assert any(k.startswith("arquivo ilegível") for k in unreadable.skipped)
    assert mtur_seed.render(reports, apply=True).startswith("mtur seed import — APPLY")


def test_values_outside_the_api_limits_are_counted_per_column_and_a_row_is_skipped_once(
    session, tmp_path
) -> None:
    root = build(tmp_path / "d")
    long = "x" * 2001  # the API's (and the schema's) limit for a text column is 2000
    write_xlsx(
        root / "Victor" / "Municipios 1 - 25.xlsx",
        {
            "Sheet1": [
                VICTOR_HEAD,
                # two bad values, nothing else: ONE skipped row, both columns named
                ["Pedra do Frade", long, long, "", "", "Pancas", UF, PANCAS],
                # two bad values and a good one: the row is written with the good one
                ["Gruta Azul", long, long, "Gratuito", "", "Pancas", UF, PANCAS],
            ]
        },
    )
    reports = mtur_seed.import_dir(session, root, apply=False)
    victor = next(r for r in reports if r.name == "Municipios 1 - 25.xlsx")

    assert dict(victor.skipped) == {"sem campo aproveitável": 1}
    assert dict(victor.invalid) == {"how_to_get_there": 2, "local_infrastructure": 2}
    assert victor.new == 1 and dict(victor.claims) == {"price": 1, "free_entry": 1}
    text = mtur_seed.render(reports, apply=False)
    assert (
        "values outside the API limits: {'how_to_get_there': 2, 'local_infrastructure': 2}" in text
    )


def test_a_retired_row_that_comes_back_unchanged_gets_live_claims_again(session, tmp_path) -> None:
    full = build(tmp_path / "a")
    mtur_seed.import_dir(session, full, apply=True)
    without = tmp_path / "b"
    build(without)
    write_xlsx(
        without / "Victor" / "Municipios 1 - 25.xlsx",
        {"Sheet1": [VICTOR_HEAD, ["Gruta Azul", "Por trilha.", "", "", "", "Pancas", UF, PANCAS]]},
    )
    mtur_seed.import_dir(session, without, apply=True)  # Pedra do Frade retired
    url = f"mtur://victor-municipios-1-25/{PANCAS}/pedra-do-frade"

    def live():
        return session.scalars(
            select(EditorialClaim.field).where(
                EditorialClaim.document_url == url, EditorialClaim.status != "superseded"
            )
        ).all()

    assert live() == []

    reports = mtur_seed.import_dir(session, full, apply=True)  # the same row is back
    victor = next(r for r in reports if r.name == "Municipios 1 - 25.xlsx")
    assert victor.changed == 1 and victor.retired == 1  # Pedra back, Gruta Azul retired now
    assert sorted(live()) == ["free_entry", "how_to_get_there", "local_infrastructure",
                              "opening_hours", "price"]  # fmt: skip

    again = counts(session)
    mtur_seed.import_dir(session, full, apply=True)
    assert counts(session) == again  # and a further identical run writes nothing


def test_a_parser_change_regenerates_the_claims_of_an_unchanged_row(
    session, tmp_path, monkeypatch
) -> None:
    root = build(tmp_path / "d")
    mtur_seed.import_dir(session, root, apply=True)
    before = counts(session)

    fixed = mtur_seed.parse_victor
    monkeypatch.setattr(
        mtur_seed, "parse_victor", lambda row: {**fixed(row), "tips": "Leve protetor solar."}
    )
    reports = mtur_seed.import_dir(session, root, apply=True)

    victor = next(r for r in reports if r.name == "Municipios 1 - 25.xlsx")
    # Pedra do Frade: same row, new output -> new version; Gruta Azul (all junk before) now has
    # a column -> a new document; every other file is untouched
    assert (victor.changed, victor.new) == (1, 1) and all(
        r.changed == r.new == 0 for r in reports if r.name != "Municipios 1 - 25.xlsx"
    )
    url = f"mtur://victor-municipios-1-25/{PANCAS}/pedra-do-frade"
    tips = session.scalars(
        select(EditorialClaim.value).where(
            EditorialClaim.document_url == url,
            EditorialClaim.field == "tips",
            EditorialClaim.status != "superseded",
        )
    ).all()
    assert tips == ["Leve protetor solar."]
    docs, versions, claims = counts(session)
    assert (docs, versions, claims) == (before[0] + 1, before[1] + 2, before[2] + 6 + 1)
    mtur_seed.import_dir(session, root, apply=True)
    assert counts(session) == (docs, versions, claims)  # the new output is now the baseline


def test_reimport_supersedes_the_mtur_how_to_get_there_and_description_of_an_older_import(
    session, tmp_path, monkeypatch
) -> None:
    """An import made before 2026-12-01 wrote ``how_to_get_there`` (RAW) and ``description``
    (seed). The current parsers' output differs, so the same rows are regenerated: those claims
    turn ``superseded`` and nothing is deleted."""
    root = build(tmp_path / "d")
    raw, seed = mtur_seed.parse_raw, mtur_seed.parse_destino_seed

    def old_raw(row):
        return {**raw(row), "how_to_get_there": "Principal forma de acesso: Rodovia."}

    def old_seed(row):
        out = seed(row)
        if "mtur_description" in out:
            out["description"] = out.pop("mtur_description")
        return out

    monkeypatch.setattr(mtur_seed, "parse_raw", old_raw)
    monkeypatch.setattr(mtur_seed, "parse_destino_seed", old_seed)
    mtur_seed.import_dir(session, root, apply=True)
    before = counts(session)
    monkeypatch.undo()

    mtur_seed.import_dir(session, root, apply=True)

    old = session.scalars(
        select(EditorialClaim).where(
            EditorialClaim.source == "mtur",
            EditorialClaim.field.in_(["how_to_get_there", "description"]),
            EditorialClaim.entity_kind == "destino",
        )
    ).all()
    assert {c.field for c in old} == {"how_to_get_there", "description"}
    assert {c.status for c in old} == {"superseded"}
    live = session.scalars(
        select(EditorialClaim.field).where(
            EditorialClaim.document_url == f"mtur://destinos_seed/{PANCAS}",
            EditorialClaim.status != "superseded",
        )
    ).all()
    assert "mtur_description" in live and "description" not in live
    docs, versions, claims = counts(session)
    assert docs == before[0] and versions > before[1] and claims > before[2]  # nothing deleted

    resolve_uf(session, UF, today=date(2027, 1, 10), sources=["mtur"])
    fields = session.get(EditorialDestination, f"ibge:{UF}:{PANCAS}").fields
    assert "how_to_get_there" not in fields and "description" not in fields
    assert "mtur_description" not in fields
