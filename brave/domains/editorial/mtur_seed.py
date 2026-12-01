"""Editorial source ``mtur``: the seed spreadsheets (Mtur seed, RAW report, Atividades por UF,
Victor, Explorador) turned into claims, deterministically — no LLM, no network.

The spreadsheets are untrusted files: they are only READ (stdlib ``zipfile`` + ``xml``: no
openpyxl dependency, same approach as ``scripts/cadastur_import.py``), never executed.

Layers, all testable without HTTP:
  - ``read_rows`` / ``decode_point``: xlsx → dict rows; hex EWKB ``geom`` → (lat, lng);
  - ``parse_*``: one pure function per file, row → ``ClaimDraft``s (junk values never become one);
  - ``import_dir`` (below): documents, versions and claims in the DB, idempotent, nothing deleted.
"""

from __future__ import annotations

import hashlib
import json
import re
import struct
import unicodedata
import uuid
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from brave.core.models import (
    EditorialClaim,
    EditorialDocument,
    EditorialDocumentVersion,
    Municipio,
)
from brave.domains.editorial.schema import ClaimDraft, claim_drafts, parse_extraction

SOURCE = "mtur"
URL_PREFIX = "mtur://"

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKG_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"


class SeedFileError(ValueError):
    """The file is not a readable xlsx, or lacks the requested sheet."""


# -- xlsx reader -----------------------------------------------------------------------------


# The spreadsheets are untrusted. A member is refused before it is read when its DECLARED
# uncompressed size (the zip's central directory) is over the cap, or when it is not stored /
# deflate: ``zipfile`` reads a deflate member in bounded chunks and stops at the declared size, but
# inflates a bzip2 / LZMA block whole, with no bound. The cap is low because sharedStrings.xml is
# parsed whole (``ET.fromstring``). A row is kept sparse (column -> cell) and cut to the header's
# columns, so a cell far to the right costs one entry, not a row as wide as it; a reference past
# Excel's last column (XFD) is refused.
MAX_MEMBER_BYTES = 50 * 1024 * 1024
MAX_COLUMNS = 16384  # XFD
_SAFE_COMPRESSION = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)


def _col_index(ref: str) -> int:
    letters = "".join(c for c in ref if c.isalpha())
    if len(letters) > 3:
        raise SeedFileError(f"cell {ref[:20]!r}: column past XFD")
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch.upper()) - 64)
    if n > MAX_COLUMNS:
        raise SeedFileError(f"cell {ref[:20]!r}: column past XFD")
    return n - 1


def _member(zf: zipfile.ZipFile, name: str) -> str:
    """``name`` after the compression and size checks (KeyError when absent, as ``zf.read``)."""
    info = zf.getinfo(name)
    if info.compress_type not in _SAFE_COMPRESSION:
        raise SeedFileError(
            f"{name}: compression {info.compress_type} refused (stored/deflate only)"
        )
    size = info.file_size
    if size > MAX_MEMBER_BYTES:
        raise SeedFileError(f"{name}: too large uncompressed ({size} bytes > {MAX_MEMBER_BYTES})")
    return name


def _text(node: ET.Element) -> str:
    return "".join(t.text or "" for t in node.iter(f"{_NS}t"))


def _sheet_path(zf: zipfile.ZipFile, sheet: str | None) -> str:
    book = ET.fromstring(zf.read(_member(zf, "xl/workbook.xml")))
    sheets = book.findall(f"{_NS}sheets/{_NS}sheet")
    if not sheets:
        raise SeedFileError("workbook without sheets")
    if sheet is None:
        chosen = sheets[0]
    else:
        chosen = next((s for s in sheets if s.get("name") == sheet), None)
        if chosen is None:
            raise SeedFileError(
                f"sheet {sheet!r} not found (have: {[s.get('name') for s in sheets]})"
            )
    rid = chosen.get(f"{_REL_NS}id")
    rels = ET.fromstring(zf.read(_member(zf, "xl/_rels/workbook.xml.rels")))
    target = next(
        (r.get("Target") for r in rels.findall(f"{_PKG_REL_NS}Relationship") if r.get("Id") == rid),
        None,
    )
    if not target:
        raise SeedFileError("sheet without a relationship target")
    return target.lstrip("/") if target.startswith("/") else f"xl/{target}"


def _grid(path: Path, sheet: str | None) -> list[dict[int, str]]:
    """The sheet's rows, each a sparse ``{column index: text}`` (empty cells left out)."""
    try:
        with zipfile.ZipFile(path) as zf:
            strings: list[str] = []
            if "xl/sharedStrings.xml" in zf.namelist():
                strings = [
                    _text(si) for si in ET.fromstring(zf.read(_member(zf, "xl/sharedStrings.xml")))
                ]
            rows: list[dict[int, str]] = []
            with zf.open(_member(zf, _sheet_path(zf, sheet))) as fh:
                for _ev, row in ET.iterparse(fh, events=("end",)):
                    if row.tag != f"{_NS}row":
                        continue
                    cells: dict[int, str] = {}
                    for c in row.findall(f"{_NS}c"):
                        kind = c.get("t")
                        if kind == "inlineStr":
                            is_ = c.find(f"{_NS}is")
                            value = _text(is_) if is_ is not None else ""
                        else:
                            v = c.find(f"{_NS}v")
                            value = (v.text or "") if v is not None else ""
                            if kind == "s" and value.isdigit():
                                value = strings[int(value)] if int(value) < len(strings) else ""
                        if value != "" and c.get("r"):
                            cells[_col_index(c.get("r") or "")] = value
                    rows.append(cells)
                    row.clear()
            return rows
    except (zipfile.BadZipFile, KeyError, ET.ParseError) as exc:
        raise SeedFileError(f"{path.name}: not a readable xlsx ({exc})") from exc
    except SeedFileError as exc:
        raise SeedFileError(f"{path.name}: {exc}") from exc


def read_rows(
    path: Path, *, sheet: str | None = None, header_key: str | None = None
) -> list[dict[str, str]]:
    """The sheet's data rows as ``{header: text}``. The header is the first row holding the cell
    ``header_key`` (default: the first non-empty row): the Atividades files carry a title above
    it, at a different row from one UF to the next. Blank rows are dropped, a cell is a stripped
    string (``12.0`` → ``12``), a repeated header keeps its first column."""
    grid = _grid(path, sheet)
    start = next(
        (i for i, r in enumerate(grid) if (header_key in r.values() if header_key else r)), None
    )
    if start is None:
        return []
    header: dict[str, int] = {}  # header text -> its (first) column; cells elsewhere are dropped
    for i in sorted(grid[start]):
        if (h := grid[start][i].strip()) and h not in header:
            header[h] = i
    out: list[dict[str, str]] = []
    for raw in grid[start + 1 :]:
        row = {h: _plain(raw.get(i, "")) for h, i in header.items()}
        if any(row.values()):
            out.append(row)
    return out


def _plain(v: str) -> str:
    v = v.strip()
    return v[:-2] if re.fullmatch(r"-?\d+\.0", v) else v


# -- geom ------------------------------------------------------------------------------------


def decode_point(hex_ewkb: str) -> tuple[float, float] | None:
    """``(lat, lng)`` of a hex EWKB Point (SRID flag allowed, either byte order), None when it
    is not one or lies outside the WGS84 range. The spreadsheets' own lat/lng columns have no
    decimal point and are never used."""
    try:
        raw = bytes.fromhex(hex_ewkb.strip())
        endian = {1: "<", 0: ">"}[raw[0]]
        (kind,) = struct.unpack_from(f"{endian}I", raw, 1)
        offset = 5
        if kind & 0x20000000:  # SRID present
            offset += 4
        if kind & 0xFF != 1:  # not a Point (a Z / M flag lives in the high bits)
            return None
        lng, lat = struct.unpack_from(f"{endian}dd", raw, offset)
    except (ValueError, KeyError, IndexError, struct.error):
        return None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    return lat, lng


# -- values ----------------------------------------------------------------------------------


def _fold(text: str) -> str:
    """lower case, no accents, every run of non-alphanumerics a single space."""
    plain = "".join(
        c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c)
    )
    return re.sub(r"[^a-z0-9]+", " ", plain).strip()


# What the spreadsheets write where a value is missing (compared folded: case and accents free).
_JUNK = {"", "nan", "nao encontrado", "informacao nao encontrada", "nao informado", "nao se aplica"}


def clean(value: Any) -> str | None:
    """The stripped text, or None for a missing value (empty, NaN, "não encontrado", "-", ...)."""
    if value is None:
        return None
    text = str(value).strip()
    return None if _fold(text) in _JUNK else text


def _get(row: Mapping[str, str], *prefixes: str) -> str | None:
    """The cleaned value of the first column whose header STARTS with one of ``prefixes``
    (folded): the RAW report's headers are long and some are cut short."""
    for prefix in prefixes:
        wanted = _fold(prefix)
        for header, value in row.items():
            if _fold(header).startswith(wanted):
                return clean(value)
    return None


def _sentence(label: str, value: str) -> str:
    return f"{label}: {value.strip().rstrip('. ')}."


# -- the five parsers: one row -> {column: value}; pure -------------------------------------

_OFFER = (
    ("oferta principal", "main"),
    ("oferta complementar", "complementary"),
    ("oferta de apoio", "support"),
)


def parse_destino_seed(row: Mapping[str, str]) -> dict[str, Any]:
    """Destinos_mtur_seed: description, offer_type and the coordinate. The coordinate comes from
    ``geom`` only: the ``latitude``/``longitude`` columns lost their decimal point."""
    out: dict[str, Any] = {}
    if text := _get(row, "descricao"):
        out["description"] = text
    category = _fold(_get(row, "categoria_turistica") or "")
    if offer := next((v for k, v in _OFFER if category.startswith(k)), None):
        out["offer_type"] = offer
    if point := decode_point(_get(row, "geom") or ""):
        out["latitude"], out["longitude"] = (round(c, 7) for c in point)
    return out


def parse_raw(row: Mapping[str, str]) -> dict[str, Any]:
    """Relatório Mtur RAW: ``how_to_get_there`` and ``connectivity_level`` from fixed templates."""
    out: dict[str, Any] = {}
    parts: list[str] = []
    ways = [
        w.strip()
        for w in re.split(r"[;\n]", _get(row, "Principal forma de acesso") or "")
        if w.strip()
    ]
    if ways:
        parts.append(_sentence("Principal forma de acesso", ", ".join(ways)))
    if transport := _get(row, "Sistema de Transporte"):
        parts.append(_sentence("Sistema de transporte", re.split(r":| \(", transport)[0]))
    if state := _get(row, "Situação do acesso"):
        parts.append(_sentence("Situação do acesso aos atrativos", state))
    if parts:  # an airport answer alone says nothing about how to get there
        if airport := _get(row, "Aeroporto"):
            parts.insert(0, _sentence("Aeroporto no município", airport.lower()))
        out["how_to_get_there"] = " ".join(parts)
    phone, internet = (
        _get(row, "Qualidade da rede de telefonia"),
        _get(row, "Qualidade do fornecimento de internet"),
    )
    if phone or internet:
        out["connectivity_level"] = "; ".join(
            f"{label}: {v}" for label, v in (("Telefonia", phone), ("Internet", internet)) if v
        )
    return out


_MONTHS = (
    "Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho",
    "Julho", "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro",
)  # fmt: skip
_MONTH_WORD = {
    **{_fold(name): i for i, name in enumerate(_MONTHS)},
    **{_fold(name)[:3]: i for i, name in enumerate(_MONTHS)},
}


def parse_months(text: str) -> list[str]:
    """The months a free text names, in calendar order: "set a abr", "Dez-Jan-Fev", "jan, jul e
    ago". A range ("a", "até", "-") joins two month words and may wrap the year; a word that is
    not a month is ignored."""
    plain = "".join(
        c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c)
    )
    tokens = re.findall(r"[a-z]+|-", re.sub("[\u2010-\u2015]", "-", plain))
    found: set[int] = set()
    previous: int | None = None  # the month word right before, while a connector may follow
    connector = False
    for token in tokens:
        month = _MONTH_WORD.get(token)
        if month is not None:
            found.add(month)
            if connector and previous is not None:
                i = previous
                while i != month:
                    i = (i + 1) % 12
                    found.add(i)
            previous, connector = month, False
        elif token in ("a", "ate", "-") and previous is not None:
            connector = True
        else:
            previous, connector = None, False
    return [_MONTHS[i] for i in sorted(found)]


def parse_atividades(row: Mapping[str, str]) -> dict[str, Any]:
    """Atividades Turísticas: ``seasonality`` (the months of the peak flow: NOT the best time to
    visit) and ``estimated_hotel_capacity`` (the bed count)."""
    out: dict[str, Any] = {}
    if months := parse_months(_get(row, "Qual o período de maior fluxo") or ""):
        out["seasonality"] = months
    beds = (_get(row, "Nº de Leitos") or "").replace(".", "")
    if beds.isdigit() and int(beds) > 0:  # 0 is an unfilled form far more often than a fact
        out["estimated_hotel_capacity"] = int(beds)
    return out


def _free_entry(price: str) -> bool | None:
    """True / False only when the text leaves no doubt; None otherwise."""
    t = _fold(price)
    if re.match(r"(acesso |entrada )?(gratuit[oa]|livre)\b", t) and not re.search(
        r"\b(ou|pago|ingresso|verificar|cobra\w*)\b", t
    ):
        return True
    if "r$" in price.lower() or ("pago" in t and "gratuit" not in t):
        return False
    return None


def _price_columns(price: str | None) -> dict[str, Any]:
    if not price:
        return {}
    out: dict[str, Any] = {"price": price}
    if (free := _free_entry(price)) is not None:
        out["free_entry"] = free
    return out


def parse_victor(row: Mapping[str, str]) -> dict[str, Any]:
    """Victor (Norteia's own research): the attraction's access, infrastructure, tips and the
    volatile price / hours (held, never pushed). ``descricao`` is context for the copywriter,
    not a column."""
    out: dict[str, Any] = {}
    if text := _get(row, "comoChegar"):
        out["how_to_get_there"] = text
    if text := _get(row, "infraestrutura"):
        out["local_infrastructure"] = text
    tips = [
        _sentence(label, v)
        for label, v in (
            ("Melhor momento para visitar", _get(row, "melhorHorario")),
            ("Guias de turismo", _get(row, "guiasTuristicos")),
        )
        if v
    ]
    if tips:
        out["tips"] = " ".join(tips)
    out |= _price_columns(_get(row, "acesso"))
    if text := _get(row, "horarioFuncionamento"):
        out["opening_hours"] = text
    return out


def parse_explorador(row: Mapping[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if text := _get(row, "Horário Funcionamento"):
        out["opening_hours"] = text
    out |= _price_columns(_get(row, "Valor da entrada"))
    if text := re.sub(r"^[\s•*\-–]+", "", _get(row, "Infraestrutura local") or ""):
        out["local_infrastructure"] = text
    if text := _get(row, "Como reservar"):
        out["tips"] = _sentence("Como reservar ou comprar", text)
    return out


def finalize(
    kind: str, name: str, fields: Mapping[str, Any], *, evidence: str
) -> tuple[list[ClaimDraft], list[str]]:
    """The parsed columns as claim drafts, through the SAME validation the extraction uses: the
    API's limits and enum (a value outside them is dropped, with its error), the stability of
    each column, and the clean-up of ``tips`` (prices / hours / people limits)."""
    entities, errors = parse_extraction(
        {
            "entities": [
                {
                    "kind": kind,
                    "name": name[:256],
                    "fields": {k: {"value": v, "evidence": evidence} for k, v in fields.items()},
                }
            ]
        }
    )
    return (claim_drafts(entities[0]) if entities else []), errors


# -- municipalities --------------------------------------------------------------------------


class Municipios:
    """The IBGE municipalities (the ``municipios`` table), looked up by code or by UF + name
    (accents and case ignored). A name shared by two municipalities of one UF resolves to none."""

    def __init__(self, rows: Iterable[tuple[str, str, str]]) -> None:
        self.by_ibge: dict[str, tuple[str, str]] = {}  # ibge -> (nome, uf)
        self._by_name: dict[tuple[str, str], str | None] = {}
        for ibge, nome, uf in rows:
            self.by_ibge[ibge] = (nome, uf)
            key = (uf, _fold(nome))
            self._by_name[key] = None if key in self._by_name else ibge

    @classmethod
    def load(cls, session: Session) -> Municipios:
        return cls(session.execute(select(Municipio.ibge_code, Municipio.nome, Municipio.uf)).all())  # type: ignore[arg-type]

    def find(self, uf: str | None, nome: str | None) -> str | None:
        return self._by_name.get(((uf or "").upper(), _fold(nome or ""))) if uf and nome else None


# -- one row: who it is about, what it says --------------------------------------------------


@dataclass(frozen=True)
class Who:
    ibge: str
    municipio: str  # the municipios-table name (what the Rio records carry)
    uf: str
    name: str  # the entity: the municipality for a destination, the attraction otherwise


NO_MUNICIPIO = "\0no municipio"  # sentinel: the row names a municipality the table does not know


def _by_code(row: Mapping[str, str], munis: Municipios, column: str) -> Who | str:
    ibge = _get(row, column) or ""
    if ibge not in munis.by_ibge:
        return "ibge desconhecido"
    nome, uf = munis.by_ibge[ibge]
    return Who(ibge, nome, uf, nome)


def _by_name(
    uf: str | None, text: str | None, munis: Municipios, name: str | None = None
) -> Who | str:
    ibge = munis.find(uf, text)
    if ibge is None:
        return NO_MUNICIPIO
    nome, uf_ = munis.by_ibge[ibge]
    return Who(ibge, nome, uf_, name or nome)


def _who_seed(row: Mapping[str, str], munis: Municipios) -> Who | str:
    return _by_code(row, munis, "codigo_ibge")


def _who_raw(row: Mapping[str, str], munis: Municipios) -> Who | str:
    return _by_code(row, munis, "Código IBGE")


def _who_atividades(row: Mapping[str, str], munis: Municipios) -> Who | str:
    return _by_name(_get(row, "UF"), _get(row, "Município"), munis)


def _who_victor(row: Mapping[str, str], munis: Municipios) -> Who | str:
    name = _get(row, "nomePrincipal")
    if not name:
        return "sem nome"
    who = _by_code(row, munis, "ibge")
    if isinstance(who, Who):
        return Who(who.ibge, who.municipio, who.uf, name)
    return _by_name(_get(row, "uf"), _get(row, "municipio"), munis, name)


def _who_explorador(row: Mapping[str, str], munis: Municipios) -> Who | str:
    """The sheet's own IBGE column is wrong: the municipality is resolved by name + UF."""
    name, text, uf = (
        _get(row, "Atração (Nome)"),
        _get(row, "Localização/Municipio"),
        _get(row, "UF"),
    )
    if not name:
        return "sem nome"
    who = _by_name(uf, text, munis, name)
    if who == NO_MUNICIPIO and text and re.search(r"[,;/]|\be\b", text):
        return "mais de um município"  # "Poconé, Cáceres e Corumbá": no single municipality
    return who


@dataclass(frozen=True)
class Spec:
    slug: str  # the file's part of the document URL: mtur://<slug>/<ibge>[/<attraction>]
    kind: str  # destino | atrativo
    parse: Callable[[Mapping[str, str]], dict[str, Any]]
    who: Callable[[Mapping[str, str], Municipios], Who | str]
    sheet: str | None = None
    header_key: str | None = None
    published: date | None = None  # None: the file's own date (its mtime)


def _slug(text: str) -> str:
    return _fold(text).replace(" ", "-")


def spec_for(path: Path) -> Spec | None:
    """What a file of the seed directory is, by name and folder; None for any other xlsx."""
    name, folder = path.name.casefold(), path.parent.name.casefold()
    if name.startswith(("~$", ".")):
        return None
    if name == "destinos_mtur_seed.xlsx":
        return Spec("destinos_seed", "destino", parse_destino_seed, _who_seed, sheet="destino_rows")
    if name.startswith("relatorio_mtur") and "raw" in name:
        # the date is in the file name (04_12_25); the file's mtime is a copy's date
        return Spec(
            "relatorio_raw", "destino", parse_raw, _who_raw, "Sheet1", published=date(2025, 12, 4)
        )
    if folder.startswith("atividades"):
        return Spec(
            f"atividades-{_slug(path.stem)}",
            "destino",
            parse_atividades,
            _who_atividades,
            header_key="UF",
        )
    if folder == "victor":
        return Spec(
            f"victor-{_slug(path.stem)}",
            "atrativo",
            parse_victor,
            _who_victor,
            published=date(2026, 4, 1),
        )
    if name.startswith("explorador_atracoes"):
        return Spec("explorador", "atrativo", parse_explorador, _who_explorador, "Atrações")
    return None


# -- the import ------------------------------------------------------------------------------


@dataclass
class FileReport:
    name: str
    kind: str = "ignorado"
    rows: int = 0
    claims: Counter[str] = field(default_factory=Counter)  # column -> claims it would write
    skipped: Counter[str] = field(default_factory=Counter)  # reason -> rows left out whole
    # column -> rows whose value for it was outside the API's limits (dropped; the row's other
    # columns still go: the row is skipped only when nothing is left)
    invalid: Counter[str] = field(default_factory=Counter)
    no_municipio: int = 0  # rows naming a municipality the table does not know
    new: int = 0  # documents (rows) never seen
    # documents regenerated (a new version, previous claims superseded): the row changed, the
    # parser's output for it changed, or a retired row came back
    changed: int = 0
    unchanged: int = 0
    retired: int = 0  # documents whose row left the file: claims superseded, document kept


@dataclass
class _Entry:
    url: str
    who: Who
    drafts: list[ClaimDraft]
    body: str  # the whole row as JSON: the provenance
    digest: str


_DROPPED = re.compile(r"dropped (\w+):")  # parse_extraction's error line for one dropped column


def _entries(spec: Spec, path: Path, munis: Municipios, report: FileReport) -> Iterator[_Entry]:
    seen: set[str] = set()
    for row in read_rows(path, sheet=spec.sheet, header_key=spec.header_key):
        report.rows += 1
        who = spec.who(row, munis)
        if who == NO_MUNICIPIO:
            report.no_municipio += 1
            continue
        if isinstance(who, str):
            report.skipped[who] += 1
            continue
        drafts, errors = finalize(
            spec.kind, who.name, spec.parse(row), evidence=f"mtur: {path.name}"
        )
        for column in {m.group(1) for e in errors if (m := _DROPPED.search(e))}:
            report.invalid[column] += 1
        if not drafts:
            report.skipped["sem campo aproveitável"] += 1
            continue
        url = f"{URL_PREFIX}{spec.slug}/{who.ibge}" + (
            f"/{_slug(who.name)[:120]}" if spec.kind == "atrativo" else ""
        )
        if url in seen:
            report.skipped["duplicada no arquivo"] += 1
            continue
        seen.add(url)
        body = json.dumps(row, ensure_ascii=False, sort_keys=True)
        # What decides "unchanged": the row AND what the parser made of it (who it is about, the
        # claims). A parser fix that changes the output regenerates the claims of an unchanged row,
        # with no version constant to remember to bump; a change with no effect writes nothing.
        output = json.dumps(
            [body, [who.ibge, who.municipio, who.uf, who.name],
             [[d.field, d.value, d.stability, d.evidence] for d in drafts]],
            ensure_ascii=False,
        )  # fmt: skip
        yield _Entry(url, who, drafts, body, hashlib.sha256(output.encode()).hexdigest())


def _write(session: Session, spec: Spec, entry: _Entry, published: date, exists: bool) -> None:
    """The document (created or updated), a new version, the previous claims superseded, the new
    ones. Nothing is deleted."""
    now = datetime.now(UTC)
    doc = session.get(EditorialDocument, entry.url) if exists else None
    if doc is None:
        doc = EditorialDocument(
            url=entry.url, source=SOURCE, uf=entry.who.uf, published_time=published,
            content_hash=entry.digest, body_text=entry.body, kml_points=[],
            fetched_at=now, extracted_at=now,
        )  # fmt: skip
        session.add(doc)
        session.flush()
    version = EditorialDocumentVersion(
        id=uuid.uuid4(), document_url=entry.url, content_hash=entry.digest, html=None, kml_raw={},
        body_text=entry.body, published_time=published, fetched_at=now,
    )  # fmt: skip
    session.add(version)
    session.flush()
    doc.content_hash, doc.body_text, doc.published_time = entry.digest, entry.body, published
    doc.uf, doc.fetched_at, doc.extracted_at, doc.error = entry.who.uf, now, now, None
    doc.current_version_id = version.id
    _supersede(session, [entry.url], now)
    for d in entry.drafts:
        destino = spec.kind == "destino"
        session.add(
            EditorialClaim(
                id=uuid.uuid4(),
                document_url=entry.url,
                version_id=version.id,
                source=SOURCE,
                entity_kind=spec.kind,
                entity_name=entry.who.name[:256],
                municipio_text=entry.who.municipio,
                canonical_key=entry.who.ibge if destino else None,
                match_method="direct" if destino else None,  # a destination is known by its IBGE
                field=d.field,
                value=d.value,
                stability=d.stability,
                evidence=d.evidence,
                published_time=published,
                # an attraction waits for the resolver's matcher; volatile columns are held
                status="matched"
                if destino
                else ("held_volatile" if d.stability == "volatil" else "unmatched"),
            )  # fmt: skip
        )


def _supersede(session: Session, urls: list[str], now: datetime) -> None:
    session.execute(
        update(EditorialClaim)
        .where(EditorialClaim.document_url.in_(urls), EditorialClaim.status != "superseded")
        .values(
            superseded_from_status=EditorialClaim.status, status="superseded", superseded_at=now
        )
    )


def import_dir(session: Session, root: Path, *, apply: bool = False) -> list[FileReport]:
    """Read every known spreadsheet under ``root``; with ``apply`` write documents, versions and
    claims of the source ``mtur`` (the caller commits), else only report what would be written.

    Idempotent: a row whose hash (the row + what the parser made of it) equals its document's and
    that still has live claims is left alone; a changed row, a changed parser output, or a retired
    row that came back is a new version and its previous claims turn ``superseded``; a row that left the file has its
    claims superseded (document and versions stay). The files are only read, never executed."""
    munis = Municipios.load(session)
    known = dict(
        session.execute(
            select(EditorialDocument.url, EditorialDocument.content_hash).where(
                EditorialDocument.source == SOURCE
            )
        ).all()
    )
    # documents with at least one live claim: a retired row that comes back unchanged has none,
    # and must get its claims again
    live = set(
        session.scalars(
            select(EditorialClaim.document_url)
            .where(EditorialClaim.source == SOURCE, EditorialClaim.status != "superseded")
            .distinct()
        )
    )
    reports: list[FileReport] = []
    for path in sorted(root.rglob("*.xlsx")):
        spec = spec_for(path)
        report = FileReport(path.name)
        reports.append(report)
        if spec is None or path.name.startswith("~$"):
            continue
        report.kind = spec.kind
        published = spec.published or date.fromtimestamp(path.stat().st_mtime)
        seen: set[str] = set()
        try:
            for entry in _entries(spec, path, munis, report):
                seen.add(entry.url)
                for d in entry.drafts:
                    report.claims[d.field] += 1
                if entry.url not in known:
                    report.new += 1
                elif known[entry.url] != entry.digest or entry.url not in live:
                    report.changed += 1
                else:
                    report.unchanged += 1
                    continue
                if apply:
                    _write(session, spec, entry, published, entry.url in known)
                    known[entry.url] = entry.digest
                    live.add(entry.url)
        except SeedFileError as exc:
            report.skipped[f"arquivo ilegível: {exc}"] += 1
            continue
        if report.rows == 0:
            continue  # an empty read is no proof the rows left: never retire on it
        prefix = f"{URL_PREFIX}{spec.slug}/"
        gone = [u for u in known if u.startswith(prefix) and u not in seen]
        retiring = sorted(u for u in gone if u in live)
        report.retired = len(retiring)
        if apply and retiring:
            _supersede(session, retiring, datetime.now(UTC))
            live.difference_update(retiring)
    if apply:
        session.flush()
    return reports


def render(reports: list[FileReport], *, apply: bool) -> str:
    """The run's summary, one block per file."""
    lines = [f"mtur seed import — {'APPLY' if apply else 'DRY RUN (nothing written)'}"]
    for r in reports:
        lines.append(f"\n{r.name} [{r.kind}]")
        if r.kind == "ignorado":
            lines.append("  not a known seed file: ignored")
            continue
        lines.append(f"  rows read: {r.rows}")
        lines.append(f"  claims: {dict(sorted(r.claims.items())) or '-'}")
        lines.append(
            f"  documents: {r.new} new, {r.changed} changed, {r.unchanged} unchanged, {r.retired} retired"
        )
        lines.append(f"  skipped: {dict(sorted(r.skipped.items())) or '-'}")
        lines.append(f"  values outside the API limits: {dict(sorted(r.invalid.items())) or '-'}")
        lines.append(f"  rows without a known municipality: {r.no_municipio}")
    return "\n".join(lines)
