"""Editorial source ``mtur``: the seed spreadsheets → deterministic claim drafts (no LLM).

Pure seams: the xlsx reader (openpyxl behind a zip check) and the five row parsers. Fixtures are
tiny xlsx written here (``tests/fakes/xlsx.py``, openpyxl), never the real files."""

from __future__ import annotations

import struct
import zipfile

import pytest

from brave.domains.editorial import mtur_seed as m
from tests.fakes.xlsx import write_xlsx


def test_reader_gives_dict_rows_keeps_blank_cells_aligned_and_picks_the_sheet(tmp_path) -> None:
    p = write_xlsx(
        tmp_path / "a.xlsx",
        {
            "outra": [["x"], ["1"]],
            "destino_rows": [
                ["lixo", "", ""],  # a title row above the header
                ["A", "B", "C"],
                ["a1", None, "c1"],  # the blank B must not shift C
                [None, "b2", 7],
            ],
        },
    )
    assert m.read_rows(p, sheet="destino_rows", header_key="A") == [
        {"A": "a1", "B": "", "C": "c1"},
        {"A": "", "B": "b2", "C": "7"},
    ]
    assert m.read_rows(p)[0] == {"x": "1"}  # first sheet, header on the first row
    with pytest.raises(m.SeedFileError):
        m.read_rows(p, sheet="nao existe")
    bad = tmp_path / "b.xlsx"
    bad.write_bytes(b"not a zip")
    with pytest.raises(m.SeedFileError):
        m.read_rows(bad)


def _rewrite(src, dst, member: str, data: bytes) -> None:
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w") as zout:
        for info in zin.infolist():
            zout.writestr(info, data if info.filename == member else zin.read(info))


def _forge_sizes(src, dst, sizes: dict[str, int]) -> None:
    """Copy ``src`` with the central directory declaring ``sizes`` (uncompressed) for members."""
    blob = bytearray(src.read_bytes())
    entry = blob.find(b"PK\x01\x02")
    while entry != -1:
        name_len = struct.unpack_from("<H", blob, entry + 28)[0]
        name = bytes(blob[entry + 46 : entry + 46 + name_len]).decode()
        if name in sizes:
            blob[entry + 24 : entry + 28] = struct.pack("<I", sizes[name])
        entry = blob.find(b"PK\x01\x02", entry + 4)
    dst.write_bytes(bytes(blob))


def test_a_member_declaring_a_huge_uncompressed_size_is_refused_before_it_is_read(tmp_path) -> None:
    """Untrusted file: a zip bomb must not be inflated. The central directory is forged to
    declare 300 MB for the sheet; the file is refused on the declared size alone."""
    p = write_xlsx(tmp_path / "a.xlsx", {"S": [["A"], ["1"]]})
    forged = tmp_path / "bomb.xlsx"
    _forge_sizes(p, forged, {"xl/worksheets/sheet1.xml": 300 * 1024 * 1024})
    assert zipfile.ZipFile(forged).getinfo("xl/worksheets/sheet1.xml").file_size > 50 * 1024 * 1024
    with pytest.raises(m.SeedFileError, match="too large"):
        m.read_rows(forged)


def test_members_under_the_cap_one_by_one_but_over_200_mb_together_are_refused(tmp_path) -> None:
    p = write_xlsx(tmp_path / "a.xlsx", {"S": [["A"], ["1"]]})
    padded = tmp_path / "padded.xlsx"
    with zipfile.ZipFile(p) as zin, zipfile.ZipFile(padded, "w") as zout:
        for info in zin.infolist():
            zout.writestr(info, zin.read(info))
        for i in range(5):
            zout.writestr(f"xl/media/image{i}.bin", b"x")
    forged = tmp_path / "many.xlsx"
    _forge_sizes(padded, forged, {f"xl/media/image{i}.bin": 45 * 1024 * 1024 for i in range(5)})
    with pytest.raises(m.SeedFileError, match="too large"):
        m.read_rows(forged)


def test_a_wrong_dimension_tag_does_not_truncate_the_columns_or_the_rows(tmp_path) -> None:
    """read_only openpyxl trusts the sheet's <dimension>; a file declaring A1:A1 must still be
    read whole."""
    import re

    p = write_xlsx(
        tmp_path / "a.xlsx", {"S": [["A", "B", "C"], ["a1", "b1", "c1"], ["a2", "b2", "c2"]]}
    )
    with zipfile.ZipFile(p) as zf:
        sheet = zf.read("xl/worksheets/sheet1.xml")
    assert b"<dimension" in sheet
    forged = tmp_path / "dim.xlsx"
    _rewrite(
        p,
        forged,
        "xl/worksheets/sheet1.xml",
        re.sub(rb'<dimension ref="[^"]*"', b'<dimension ref="A1:A1"', sheet),
    )
    assert m.read_rows(forged) == [
        {"A": "a1", "B": "b1", "C": "c1"},
        {"A": "a2", "B": "b2", "C": "c2"},
    ]


def test_a_row_index_far_down_the_sheet_fails_fast_instead_of_iterating_the_gap(tmp_path) -> None:
    """read_only openpyxl yields one empty row per missing index: r=1e9 would be a billion."""
    import time

    p = write_xlsx(tmp_path / "a.xlsx", {"S": [["A"], ["1"]]})
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    sheet = (
        f'<worksheet xmlns="{ns}"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>A</t></is></c></row>'
        '<row r="1000000000"><c r="A1000000000" t="inlineStr"><is><t>x</t></is></c></row>'
        "</sheetData></worksheet>"
    ).encode()
    far = tmp_path / "far.xlsx"
    _rewrite(p, far, "xl/worksheets/sheet1.xml", sheet)
    began = time.monotonic()
    with pytest.raises(m.SeedFileError, match="rows"):
        m.read_rows(far)
    assert time.monotonic() - began < 10


def test_a_header_of_blanks_only_gives_no_rows(tmp_path) -> None:
    p = write_xlsx(tmp_path / "a.xlsx", {"S": [["   ", "  "], ["x", "y"]]})
    assert m.read_rows(p) == []


def test_rows_with_only_a_far_column_cost_no_memory_and_cells_past_the_header_are_dropped(
    tmp_path,
) -> None:
    """A few KB compressed of rows that each hold one cell at XFD must not become 16384 slots per
    row: only the header's columns are read."""
    import tracemalloc

    p = write_xlsx(tmp_path / "a.xlsx", {"S": [["A"], ["1"]]})
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    far = "".join(
        f'<row r="{i}"><c r="A{i}" t="inlineStr"><is><t>a{i}</t></is></c>'
        f'<c r="XFD{i}" t="inlineStr"><is><t>z</t></is></c></row>'
        for i in range(2, 3002)
    )
    sheet = (
        f'<worksheet xmlns="{ns}"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>A</t></is>'
        f"</c></row>{far}</sheetData></worksheet>"
    ).encode()
    wide = tmp_path / "wide.xlsx"
    _rewrite(p, wide, "xl/worksheets/sheet1.xml", sheet)

    tracemalloc.start()
    rows = m.read_rows(wide)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert len(rows) == 3000 and rows[0] == {"A": "a2"}  # the XFD cell is past the header: gone
    assert peak < 30 * 1024 * 1024  # dense rows would need ~400 MB here


def test_a_member_compressed_with_bzip2_or_lzma_is_refused(tmp_path) -> None:
    """Only stored / deflate: ``zipfile`` inflates bzip2 and LZMA blocks without a size bound."""
    p = write_xlsx(tmp_path / "a.xlsx", {"S": [["A"], ["1"]]})
    for method in (zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA):
        bad = tmp_path / f"c{method}.xlsx"
        with zipfile.ZipFile(p) as zin, zipfile.ZipFile(bad, "w") as zout:
            for info in zin.infolist():
                comp = (
                    method if info.filename == "xl/worksheets/sheet1.xml" else zipfile.ZIP_DEFLATED
                )
                zout.writestr(info.filename, zin.read(info), compress_type=comp)
        with pytest.raises(m.SeedFileError, match="compression"):
            m.read_rows(bad)


def _ewkb_point(lon: float, lat: float, *, big: bool = False) -> str:
    """hex EWKB, SRID 4326 Point (PostGIS little-endian by default)."""
    if big:
        return (b"\x00" + struct.pack(">IIdd", 0x20000001, 4326, lon, lat)).hex().upper()
    return (b"\x01" + struct.pack("<IIdd", 0x20000001, 4326, lon, lat)).hex().upper()


def test_geom_decodes_ewkb_to_lat_lng() -> None:
    assert m.decode_point(_ewkb_point(-38.5014, -12.9714)) == (-12.9714, -38.5014)
    assert m.decode_point(_ewkb_point(-46.6333, -23.5505, big=True)) == (-23.5505, -46.6333)
    for junk in ("", "zz", "0101", _ewkb_point(-38.5, 99.0)):  # junk / out of range
        assert m.decode_point(junk) is None


# -- junk values -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "junk",
    ["", "  ", "nan", "NaN", "não encontrado", "Não encontrado", "Informação não encontrada",
     "INFORMACAO NAO ENCONTRADA", "não informado", "Nao informado", "-", "Não se aplica", None],
)  # fmt: skip
def test_junk_values_are_dropped(junk) -> None:
    assert m.clean(junk) is None


def test_a_real_value_is_kept_stripped() -> None:
    assert m.clean("  Gratuito \n") == "Gratuito"


# -- Destinos_mtur_seed ----------------------------------------------------------------------

SEED_ROW = {
    "codigo_ibge": "1100023",
    "municipio_destino": "Ariquemes",
    "estado_uf": "RO",
    "regiao_turistica": "Polo Turístico Vale Do Jamari",
    "categoria_turistica": "Oferta Principal",
    "tags_destino": '["Aventura","Pesca"]',
    "descricao": "Tendo um grande potencial econômico, se destaca na região.",
    "latitude": "-9978684",  # no decimal point: must never be used
    "longitude": "-6.3056846E7",
    "geom": _ewkb_point(-63.056846, -9.978684),
}


def test_seed_row_gives_description_offer_type_and_the_geom_coordinate() -> None:
    assert m.parse_destino_seed(SEED_ROW) == {
        "description": "Tendo um grande potencial econômico, se destaca na região.",
        "offer_type": "main",
        "latitude": -9.978684,
        "longitude": -63.056846,
    }


@pytest.mark.parametrize(
    "label,offer",
    [("Oferta Principal", "main"), ("Oferta Complementar", "complementary"),
     ("Oferta de apoio ao turismo", "support")],
)  # fmt: skip
def test_offer_type_from_the_category(label, offer) -> None:
    assert m.parse_destino_seed({**SEED_ROW, "categoria_turistica": label})["offer_type"] == offer


def test_seed_never_falls_back_to_the_lat_lng_columns() -> None:
    out = m.parse_destino_seed(
        {**SEED_ROW, "geom": "", "categoria_turistica": "Outra", "descricao": "não encontrado"}
    )
    assert out == {}  # no geom → no coordinate; unknown category → none; junk text → none


# -- Relatorio RAW ---------------------------------------------------------------------------

RAW_ROW = {
    "UF": "AC",
    "Código IBGE": "1200054",
    "Aeroporto": "Sim",
    "Sistema de Transporte": "Transporte rodoviário de passageiros: (Transporte rodoviário coletivo de passageiros, táxi)",
    "Principal forma de acesso ao(s) destino(s) turístico(s)": "Aeroporto;\nRodovia",
    "Situação do acesso aos Atrativos Turísticos": "Boa",
    "Qualidade da rede de telefonia celular": "Regular",
    "Qualidade do fornecimento de internet": "Ótima",
}


def test_raw_row_composes_how_to_get_there_and_connectivity_from_fixed_templates() -> None:
    assert m.parse_raw(RAW_ROW) == {
        "how_to_get_there": (
            "Aeroporto no município: sim. Principal forma de acesso: Aeroporto, Rodovia. "
            "Sistema de transporte: Transporte rodoviário de passageiros. "
            "Situação do acesso aos atrativos: Boa."
        ),
        "connectivity_level": "Telefonia: Regular; Internet: Ótima",
    }


def test_raw_columns_are_matched_by_a_normalised_prefix_and_junk_parts_are_left_out() -> None:
    row = {
        "Aeroporto": "-",
        "Principal forma de acesso ao(s) destino(s) tu": "Rodovia",  # a truncated header
        "SITUAÇÃO DO ACESSO aos atrativos turísticos": "-",
        "Qualidade da rede de telefonia celular": "Boa",
        "Qualidade do fornecimento de internet": "",
    }
    assert m.parse_raw(row) == {
        "how_to_get_there": "Principal forma de acesso: Rodovia.",
        "connectivity_level": "Telefonia: Boa",
    }
    assert m.parse_raw({"Aeroporto": "Não"}) == {}  # an airport answer alone says nothing on access


# -- Atividades ------------------------------------------------------------------------------

ATIV_PERIOD = "Qual o período de maior fluxo turístico? (descreva os meses de Jan-Dez)."


@pytest.mark.parametrize(
    "text,months",
    [
        ("setembro a abril", ["Janeiro", "Fevereiro", "Março", "Abril", "Setembro", "Outubro", "Novembro", "Dezembro"]),
        ("Janeiro, Julho a Setembro", ["Janeiro", "Julho", "Agosto", "Setembro"]),
        ("JAN, FEV E MAR", ["Janeiro", "Fevereiro", "Março"]),
        ("jan-fev jun-jul", ["Janeiro", "Fevereiro", "Junho", "Julho"]),
        ("Dez-Jan-Fev", ["Janeiro", "Fevereiro", "Dezembro"]),
        ("Alta temporada nos meses de dezembro, janeiro e julho.", ["Janeiro", "Julho", "Dezembro"]),
        ("Abril - Junho /Novembro - Janeiro", ["Janeiro", "Abril", "Maio", "Junho", "Novembro", "Dezembro"]),
        ("De segunda a quinta, semanalmente, devido ao fluxo de negócios", []),
        ("0", []),
    ],
)  # fmt: skip
def test_months_of_the_peak_period(text, months) -> None:
    assert m.parse_months(text) == months


def test_atividades_row_gives_seasonality_and_the_bed_count() -> None:
    row = {
        "UF": "AL",
        "Município": "Água Branca",
        "Nº de Leitos": "46",
        ATIV_PERIOD: "Junho a Agosto",
    }
    assert m.parse_atividades(row) == {
        "seasonality": ["Junho", "Julho", "Agosto"],
        "estimated_hotel_capacity": 46,
    }
    assert m.parse_atividades({**row, "Nº de Leitos": "1.349", ATIV_PERIOD: ""}) == {
        "estimated_hotel_capacity": 1349
    }
    assert m.parse_atividades({**row, "Nº de Leitos": "0", ATIV_PERIOD: "não informado"}) == {}
    assert m.parse_atividades({**row, "Nº de Leitos": "muitos"}) == {
        "seasonality": ["Junho", "Julho", "Agosto"]
    }


# -- Victor ----------------------------------------------------------------------------------

VICTOR_ROW = {
    "nomePrincipal": "Cais do Porto",
    "outrosNomes": "Estação do Porto",
    "latWGS84": "-76286",
    "lonWGS84": "-726703",
    "comoChegar": "No centro da cidade, a pé.",
    "descricao": "Construído em 1912.",
    "horarioFuncionamento": "Acesso livre 24 horas",
    "melhorHorario": "Final da tarde",
    "acesso": "Gratuito",
    "infraestrutura": "Praça ao redor com bancos.",
    "guiasTuristicos": "Informação não encontrada",
    "municipio": "Cruzeiro do Sul",
    "uf": "AC",
    "ibge": "1200203",
}


def test_victor_row_fills_the_attraction_columns() -> None:
    assert m.parse_victor(VICTOR_ROW) == {
        "how_to_get_there": "No centro da cidade, a pé.",
        "local_infrastructure": "Praça ao redor com bancos.",
        "tips": "Melhor momento para visitar: Final da tarde.",
        "price": "Gratuito",
        "free_entry": True,
        "opening_hours": "Acesso livre 24 horas",
    }


def test_victor_tips_join_the_best_time_and_the_guides_and_junk_leaves_a_column_out() -> None:
    row = {**VICTOR_ROW, "guiasTuristicos": "Guias disponíveis na cidade.", "melhorHorario": "não encontrado",
           "comoChegar": "", "acesso": "Gratuito ou pago (verificar na bilheteria)"}  # fmt: skip
    out = m.parse_victor(row)
    assert out["tips"] == "Guias de turismo: Guias disponíveis na cidade."
    assert "how_to_get_there" not in out
    assert out["price"] == "Gratuito ou pago (verificar na bilheteria)" and "free_entry" not in out


# -- Explorador ------------------------------------------------------------------------------

EXPL_ROW = {
    "Atração (Nome)": "Ponte JK",
    "Localização/Municipio": "Brasília",
    "UF": "DF",
    "Codigo IBGE": "0000000",  # not trusted
    "Horário Funcionamento": "Livre acesso, 24h",
    "Valor da entrada": "Em torno de R$ 15 a R$ 20",
    "Como reservar/comprar": "Presencial",
    "Infraestrutura local da atração": "• Estacionamento próximo - Área para pedestres",
}


def test_explorador_row_fills_the_attraction_columns() -> None:
    assert m.parse_explorador(EXPL_ROW) == {
        "opening_hours": "Livre acesso, 24h",
        "price": "Em torno de R$ 15 a R$ 20",
        "free_entry": False,
        "local_infrastructure": "Estacionamento próximo - Área para pedestres",
        "tips": "Como reservar ou comprar: Presencial.",
    }
    junk = {**EXPL_ROW, "Horário Funcionamento": "não encontrado", "Valor da entrada": "não encontrado",
            "Como reservar/comprar": "Não se aplica", "Infraestrutura local da atração": ""}  # fmt: skip
    assert m.parse_explorador(junk) == {}


# -- the entity layer: the API's limits and the D3 clean-up -----------------------------------


def test_finalize_applies_the_api_limits_stability_and_the_tips_cleanup() -> None:
    drafts, errors = m.finalize(
        "destino", "Pancas",
        {"connectivity_level": "x" * 51, "estimated_hotel_capacity": 10, "latitude": 99.0},
        evidence="mtur: a.xlsx",
    )  # fmt: skip
    assert [(d.field, d.value, d.stability, d.evidence) for d in drafts] == [
        ("estimated_hotel_capacity", 10, "estavel", "mtur: a.xlsx")
    ]
    assert len(errors) == 2

    drafts, _ = m.finalize(
        "atrativo", "Ponte",
        {"tips": "Vá cedo. Melhor momento: das 8h às 10h.", "price": "R$ 10", "free_entry": False},
        evidence="e",
    )  # fmt: skip
    assert {d.field: (d.value, d.stability) for d in drafts} == {
        "tips": ("Vá cedo.", "estavel"),  # the sentence with hours is volatile: dropped (D3)
        "price": ("R$ 10", "volatil"),
        "free_entry": (False, "volatil"),
    }
