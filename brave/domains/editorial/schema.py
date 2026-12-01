"""What the extraction model returns, validated against norteia-api's limits.

One extraction = the entities of one post, each with only the columns the post states
(``Fact`` = a rewritten ``value`` + a short literal ``evidence`` kept for audit, never
published). Limits and the ``pace_profile`` enum mirror the API's destination ingest, so a
value the API would 422 is rejected here, per entity, instead of poisoning a push.

Stability is NOT asked of the model: it is fixed per column (``stability_of``). ``tips`` is
cleaned of prices, opening hours and people limits before it is stored (D3).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_validator,
)

from brave.core.mar.service import EDITORIAL_ATTRACTION_FIELDS


def _short(n: int) -> Any:
    return Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=n)]


def _clip(v: Any) -> Any:
    return v[:300] if isinstance(v, str) else v


Text = _short(2000)
Seasons = Annotated[list[_short(300)], Field(min_length=1, max_length=12)]
Latitude = Annotated[float, Field(ge=-90, le=90)]
Longitude = Annotated[float, Field(ge=-180, le=180)]


class Fact[T](BaseModel):
    model_config = ConfigDict(extra="ignore")  # e.g. a "stability" hint: the code decides

    value: T
    evidence: Annotated[str, BeforeValidator(_clip)] = ""


class DestinoFields(BaseModel):
    model_config = ConfigDict(extra="ignore")

    best_time_to_visit: Fact[Text] | None = None
    seasonality: Fact[Seasons] | None = None
    how_to_get_there: Fact[Text] | None = None
    recommended_duration: Fact[_short(100)] | None = None
    tips: Fact[Text] | None = None
    safety_alerts: Fact[Text] | None = None
    estimated_spending_range: Fact[_short(100)] | None = None
    predominant_audience_profile: Fact[_short(200)] | None = None
    pace_profile: Fact[Literal["lento", "equilibrado", "intenso"]] | None = None
    connectivity_level: Fact[_short(50)] | None = None
    # Filled only by the ``mtur`` source (mtur_seed.py), never by the extraction model: see
    # ``MTUR_ONLY`` — the API's own limits and enum, so a bad value is dropped here.
    description: Fact[Text] | None = None  # pushed; written by the copy_destino source
    # The Mtur's own text: context for the destination copywriter, NEVER pushed (CONTEXT_ONLY).
    mtur_description: Fact[Text] | None = None
    offer_type: Fact[Literal["main", "complementary", "support"]] | None = None
    latitude: Fact[Latitude] | None = None
    longitude: Fact[Longitude] | None = None
    estimated_hotel_capacity: Fact[Annotated[int, Field(ge=0)]] | None = None

    @field_validator("seasonality", mode="before")
    @classmethod
    def _season_as_array(cls, v: Any) -> Any:
        if isinstance(v, dict) and isinstance(v.get("value"), str):
            return {**v, "value": [v["value"]]}
        return v


class AtrativoFields(BaseModel):
    model_config = ConfigDict(extra="ignore")

    free_entry: Fact[bool] | None = None
    price: Fact[Text] | None = None
    opening_hours: Fact[Text] | None = None
    how_to_get_there: Fact[Text] | None = None
    tips: Fact[Text] | None = None
    local_infrastructure: Fact[Text] | None = None
    curiosities: Fact[Text] | None = None
    accessibility: Fact[Text] | None = None
    safety_alerts: Fact[Text] | None = None
    estimated_capacity: Fact[Text] | None = None
    conservation_level: Fact[Text] | None = None


class DestinoEntity(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["destino"]
    name: _short(256)  # type: ignore[valid-type]
    municipio: str | None = None
    fields: DestinoFields = DestinoFields()


class AtrativoEntity(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["atrativo"]
    name: _short(256)  # type: ignore[valid-type]
    municipio: str | None = None
    fields: AtrativoFields = AtrativoFields()


Entity = Annotated[DestinoEntity | AtrativoEntity, Field(discriminator="kind")]


_ENTITY = TypeAdapter(Entity)


def _where(exc: ValidationError) -> list[tuple[str | None, str]]:
    """(column or None, "loc: msg") per error; column when the error sits under fields.<col>."""
    out: list[tuple[str | None, str]] = []
    for e in exc.errors():
        loc = [str(p) for p in e["loc"]]
        column = loc[loc.index("fields") + 1] if "fields" in loc[:-1] else None
        out.append((column, f"{'.'.join(loc)}: {e['msg']}"))
    return out


def parse_extraction(raw: Any) -> tuple[list[DestinoEntity | AtrativoEntity], list[str]]:
    """Validate entity by entity: ``(valid entities, one error line per dropped fact/entity)``.

    A value outside the API's limits or enum drops ONLY that fact (the entity and its other
    columns stay, like an unreadable free_entry in ``from_wire``); an entity is dropped only
    when something outside its columns is invalid (e.g. an empty name).
    """
    items = raw.get("entities") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        return [], ["no 'entities' list in the model output"]
    entities: list[DestinoEntity | AtrativoEntity] = []
    errors: list[str] = []
    for i, item in enumerate(items):
        name = item.get("name") if isinstance(item, dict) else None
        current = item
        for _ in range(2):  # the second pass validates what is left after dropping facts
            try:
                entities.append(_ENTITY.validate_python(current))
                break
            except ValidationError as exc:
                where = _where(exc)
                bad = {col: msg for col, msg in where if col is not None}
                fields = current.get("fields") if isinstance(current, dict) else None
                if not bad or len(bad) < len(where) or not isinstance(fields, dict):
                    errors.append(f"entity {i} {name!r}: " + "; ".join(m for _, m in where))
                    break
                errors.extend(
                    f"entity {i} {name!r}: dropped {col}: {msg}" for col, msg in bad.items()
                )
                current = {**current, "fields": {k: v for k, v in fields.items() if k not in bad}}
    return entities, errors


# -- stability and what travels ----------------------------------------------------------

VOLATILE_FIELDS = frozenset(
    {
        "free_entry",
        "price",
        "opening_hours",
        "estimated_capacity",
        "conservation_level",
        "safety_alerts",
    }  # fmt: skip
)
# Destination columns the extraction model never writes (not in ``COLUMNS``): a blog post must
# not fill a coordinate or a description. The ``mtur`` source writes the Mtur ones from the
# spreadsheets (mtur_description, offer_type, latitude/longitude, estimated_hotel_capacity);
# ``description`` comes from the destination copywriter (copy_destino) since 2026-12-01.
MTUR_ONLY = frozenset(
    {
        "description",
        "mtur_description",
        "offer_type",
        "latitude",
        "longitude",
        "estimated_hotel_capacity",
    }
)
# Stored as claims, never sent to the API: material for a writer, not a column of it.
CONTEXT_ONLY = frozenset({"mtur_description"})
# Stored, pushed: every stable attraction column, and every stable destination column.
ATTRACTION_PUSHED: tuple[str, ...] = EDITORIAL_ATTRACTION_FIELDS
DESTINATION_PUSHED: tuple[str, ...] = tuple(
    f for f in DestinoFields.model_fields if f not in VOLATILE_FIELDS | CONTEXT_ONLY
)


# Perishable vs perennial (user decision). A PERISHABLE column of a post more than a year old is
# not pushed on the post's word: it waits as ``pending_validation`` until a web check
# (validate.py) says it still holds. Perennial columns travel as they are. ``safety_alerts`` is
# also volatile (held before it gets here); ``structure_level`` / ``flow_level`` are listed for
# when the extraction learns them. Age is measured against today's date, not the post's.
PERISHABLE_FIELDS: dict[str, frozenset[str]] = {
    "atrativo": frozenset(
        {"local_infrastructure", "tips", "how_to_get_there", "safety_alerts", "accessibility"}
    ),
    "destino": frozenset(
        {
            "tips",
            "how_to_get_there",
            "safety_alerts",
            "connectivity_level",
            "structure_level",
            "estimated_spending_range",
            "flow_level",
        }
    ),
}
PERENNIAL_FIELDS = frozenset(
    {
        "curiosities",
        "best_time_to_visit",
        "seasonality",
        "recommended_duration",
        "pace_profile",
        "predominant_audience_profile",
    }
)
MAX_POST_AGE = timedelta(days=365)


# The official source for DESTINATIONS (user decision G1, 01/12/2026): the Mtur renews its survey
# yearly, so on a destination its claims (a) win a column over any other source (resolver) and
# (b) are exempt from the age rule below. An attraction from the same source keeps both rules:
# the most recent claim wins, and a perishable one over a year old waits for the web check.
OFFICIAL_SOURCE = "mtur"
# Per-column precedence on a DESTINATION, highest first (user decision 2026-12-01): the Norteia
# copywriter's text (copy_destino, today only ``description``) over the Mtur over any other
# source, however old; within one source the most recent claim, then the URL.
DESTINATION_SOURCE_RANK: dict[str, int] = {"copy_destino": 2, OFFICIAL_SOURCE: 1}


def needs_validation(
    kind: str, field: str, published: date | None, today: date, source: str | None = None
) -> bool:
    """True when the fact is perishable and its post is more than a year old (an undated post
    counts as old: nothing shows it is fresh)."""
    if kind == "destino" and source == OFFICIAL_SOURCE:
        return False
    if field not in PERISHABLE_FIELDS.get(kind, frozenset()):
        return False
    return published is None or today - published > MAX_POST_AGE


# The claim statuses the resolver (re-)matches on every run. Every other status is a state a
# claim was moved to (``held_volatile``, ``superseded``, …): the row stays — nothing collected
# is deleted — and is never matched, resolved nor pushed.
RESOLVABLE_STATUSES: tuple[str, ...] = ("unmatched", "ambiguous", "matched", "pending_validation")


def stability_of(field: str) -> Literal["estavel", "volatil"]:
    return "volatil" if field in VOLATILE_FIELDS else "estavel"


# D3: a price, an opening hour or a people limit is volatile and must not ride in ``tips``.
_VOLATILE_TIP = re.compile(
    r"R\$\s*\d"
    r"|\b\d{1,2}\s*(?:h|hs|:)\s*\d{0,2}\s*(?:às|as|a|até|-|–)\s*\d{1,2}\s*(?:h|hs|:|horas)"
    r"|\b(?:abre|abrem|fecha|fecham|funciona|funcionam|aberto|aberta)\b[^.]{0,60}"
    r"\d{1,2}\s*(?:h\b|hs\b|:\d{2}|horas)"
    r"|\bhor[áa]rio"
    r"|\b(?:limite|m[áa]ximo|limitad[oa]s?|até|apenas|somente)\b[^.]{0,40}\b\d+\s+pessoas"
    r"|\b\d+\s+pessoas\s+(?:por|ao|a cada)\s+(?:dia|grupo|vez|hor[áa]rio|turno)",
    re.IGNORECASE,
)


# Contact data has no place in an editorial text either: a phone, a URL, an e-mail or a handle.
_CONTACT = re.compile(
    r"\(?\b\d{2}\)?\s*\d{4,5}-?\d{4}\b|https?://|\bwww\.|[\w.+-]+@[\w-]+\.\w|(?<!\w)@\w{3,}",
    re.IGNORECASE,
)


def states_operational(text: str) -> bool:
    """True when ``text`` states a price, opening hours, a people limit (D3) or a contact."""
    return bool(_VOLATILE_TIP.search(text) or _CONTACT.search(text))


# How to get there, in a text that must not say it (the destination description): a numbered
# road (BR-101, ES-060), a distance FROM a named place ("a 30 km de Colatina"; "40 km de praias"
# is a measure), a numbered exit, "pegue a ...". A road's own name ("Rodovia do Sol") and a
# departure point ("ponto de saída") are not instructions.
_ACCESS = re.compile(
    r"\b[A-Z]{2}-\d{2,3}\b"  # a numbered road, upper case as written
    r"|\b\d+\s*km\s+(?:d[aeo]\s+)?(?:(?i:distância)\b|[A-ZÁÂÃÉÊÍÓÔÕÚÇ])"  # from a named place
    r"|(?i:\bsaída\s+\d+|\bpegue\s+a\b)"
)


def states_access(text: str) -> bool:
    """True when ``text`` gives an access instruction (road number, distance from a place,
    exit, "pegue a"): operational data for a destination description."""
    return bool(_ACCESS.search(text))


def strip_volatile_tips(text: str) -> str:
    """``text`` minus every sentence that states a price, opening hours or a people limit."""
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    return " ".join(s for s in sentences if s and not _VOLATILE_TIP.search(s))


# -- literal copy -------------------------------------------------------------------------
#
# ``value`` must be a rewrite of the post (the blog's text is not ours to republish): only
# ``evidence`` may quote it. A value sharing this many consecutive words with the post is
# held (status ``held_copied``): kept for audit, never sent.

COPY_RUN_LIMIT = 10
_WORD = re.compile(r"\w+")
_ADDRESS = re.compile(
    r"^\s*(?:rua|r\.|avenida|av\.?|pra[cç]a|p[cç]a\.?|travessa|alameda|rodovia|estrada)\b",
    re.IGNORECASE,
)
_ADDRESS_NUMBER = re.compile(r"\d|\bs/n\b", re.IGNORECASE)
_ADDRESS_MAX_WORDS = 15


def _words(text: str) -> list[str]:
    folded = unicodedata.normalize("NFKD", text.casefold())
    return _WORD.findall("".join(c for c in folded if not unicodedata.combining(c)))


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(str(v) for v in value)
    return ""  # a boolean carries no wording


def longest_shared_run(value: Any, body: str) -> int:
    """Most consecutive words ``value`` shares, in order, with ``body`` (case, accents and
    punctuation ignored)."""
    mine, theirs = _words(_as_text(value)), _words(body)
    where: dict[str, list[int]] = {}
    for i, word in enumerate(theirs):
        where.setdefault(word, []).append(i)
    best = 0
    previous: dict[int, int] = {}  # body index -> run ending there, for the previous value word
    for word in mine:
        current = {i: previous.get(i - 1, 0) + 1 for i in where.get(word, ())}
        best = max(best, *current.values(), 0)
        previous = current
    return best


def is_address(value: Any) -> bool:
    """A street address (rua / av. / praça… + a number or ``s/n``): a place's address is a
    fact that can only be written one way, so quoting it is not a copy."""
    text = _as_text(value)
    return bool(
        _ADDRESS.match(text)
        and _ADDRESS_NUMBER.search(text)
        and len(_words(text)) <= _ADDRESS_MAX_WORDS
    )


def is_copied(value: Any, body: str, *, limit: int = COPY_RUN_LIMIT) -> bool:
    """True when ``value`` repeats ``limit`` or more consecutive words of ``body`` and is not
    an address."""
    return not is_address(value) and longest_shared_run(value, body) >= limit


@dataclass(frozen=True)
class ClaimDraft:
    field: str
    value: Any  # str | bool | list[str]
    stability: str
    evidence: str


def claim_drafts(entity: DestinoEntity | AtrativoEntity) -> list[ClaimDraft]:
    """One draft per filled column; ``tips`` cleaned by D3 (dropped when nothing is left)."""
    drafts: list[ClaimDraft] = []
    for name in type(entity.fields).model_fields:
        fact = getattr(entity.fields, name)
        if fact is None:
            continue
        value = fact.value
        if name == "tips":
            value = strip_volatile_tips(value)
            if not value:
                continue
        drafts.append(ClaimDraft(name, value, stability_of(name), fact.evidence))
    return drafts


# -- the wire format of the strict extraction tool ------------------------------------------
#
# What the MODEL fills, not what the code validates. strict: true caps a request at 24 optional
# parameters and 16 union-typed ones (over that: 400 "Schema is too complex for compilation")
# and supports neither minLength/maxLength nor oneOf. One optional, nullable field per column
# (the shape above) blows both caps, so the tool takes a flat list of facts: every property
# required, no unions, no string limits. ``from_wire`` turns it back into the column shape,
# and ``parse_extraction`` applies the API's limits and enum to it as before.

COLUMNS: tuple[str, ...] = tuple(
    sorted((set(DestinoFields.model_fields) | set(AtrativoFields.model_fields)) - MTUR_ONLY)
)


class WireFact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: Literal[COLUMNS]  # type: ignore[valid-type]
    value: str
    evidence: str


class WireEntity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["destino", "atrativo"]
    name: str
    municipio: str  # "" when the post does not say
    facts: list[WireFact]


class WireExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entities: list[WireEntity]


class WireError(ValueError):
    """The tool input does not match the wire schema."""


def _strict(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _strict(v) for k, v in node.items() if k != "title"}
    if isinstance(node, list):
        return [_strict(v) for v in node]
    return node


def wire_rules() -> str:
    """The API's limits and enum, in words, for the tool description: the strict wire schema
    cannot carry string limits, so the model reads them here (generated from the column
    models: one source). A value outside them is dropped as a fact by parse_extraction."""
    rules: dict[str, str] = {}
    for model in (DestinoFields, AtrativoFields):
        schema = model.model_json_schema()
        for column, prop in schema["properties"].items():
            if column in MTUR_ONLY:
                continue
            ref = next((a["$ref"] for a in prop.get("anyOf", []) if "$ref" in a), None)
            if ref is None:
                continue
            value = schema["$defs"][ref.rsplit("/", 1)[-1]]["properties"]["value"]
            if value.get("enum"):
                rules[column] = " | ".join(value["enum"])
            elif value.get("maxLength", 2000) < 2000:
                rules[column] = f"até {value['maxLength']} caracteres"
    rules["free_entry"] = "sim | não"
    rules["seasonality"] = 'períodos curtos separados por ";"'
    body = "; ".join(f"{c}: {r}" for c, r in sorted(rules.items()))
    return f"Limites da norteia-api (um valor fora deles é descartado): {body}."


def wire_json_schema() -> dict[str, Any]:
    """The extraction tool's input_schema (strict mode: see the section comment)."""
    return _strict(WireExtraction.model_json_schema())


_YES = {"sim", "true", "yes", "gratuito", "gratuita", "gratis", "grátis"}
_NO = {"não", "nao", "false", "no", "pago", "paga"}


def from_wire(raw: Any) -> dict[str, Any]:
    """The column shape ``parse_extraction`` reads (``{"entities": [{kind, name, municipio,
    fields: {column: {value, evidence}}}]}``). Typed columns: ``free_entry`` sim/não → bool
    (anything else dropped), ``seasonality`` ";"-separated → list. A repeated column keeps
    its first value. Raises ``WireError`` when ``raw`` is not the wire schema."""
    try:
        wire = WireExtraction.model_validate(raw)
    except ValidationError as exc:
        raise WireError(str(exc)[:500]) from exc
    entities: list[dict[str, Any]] = []
    for e in wire.entities:
        fields: dict[str, Any] = {}
        for fact in e.facts:
            if fact.field in fields:
                continue
            value: Any = fact.value
            if fact.field == "free_entry":
                word = value.strip().lower()
                if word not in _YES | _NO:
                    continue
                value = word in _YES
            elif fact.field == "seasonality":
                value = [p.strip() for p in value.split(";") if p.strip()]
            fields[fact.field] = {"value": value, "evidence": fact.evidence}
        entities.append(
            {
                "kind": e.kind,
                "name": e.name,
                "municipio": e.municipio.strip() or None,
                "fields": fields,
            }
        )
    return {"entities": entities}
