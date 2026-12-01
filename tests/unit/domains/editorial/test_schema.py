"""Extraction schema: the API's enum and limits, seasonality as an array, stability per
column and the D3 clean-up of ``tips``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from brave.domains.editorial.schema import (
    DESTINATION_PUSHED,
    WireError,
    claim_drafts,
    from_wire,
    parse_extraction,
    stability_of,
    strip_volatile_tips,
    wire_json_schema,
)

FIX = Path(__file__).resolve().parents[3] / "fixtures" / "editorial"


def _entity(kind: str = "destino", **fields) -> dict:
    return {
        "kind": kind,
        "name": "Anchieta",
        "municipio": "Anchieta",
        "fields": {k: {"value": v, "evidence": "trecho"} for k, v in fields.items()},
    }


def test_the_spike_output_for_anchieta_validates_as_is() -> None:
    raw = json.loads((FIX / "extraction-anchieta-es.json").read_text(encoding="utf-8"))
    entities, errors = parse_extraction(raw)
    assert errors == [] and len(entities) == 24
    anchieta = entities[0]
    assert anchieta.kind == "destino" and anchieta.name == "Anchieta"
    # the spike wrote seasonality as a sentence; the API wants an array
    assert anchieta.fields.seasonality.value == [
        raw["entities"][0]["fields"]["seasonality"]["value"]
    ]


@pytest.mark.parametrize(
    "field, value",
    [
        ("pace_profile", "moderado"),  # not lento|equilibrado|intenso
        ("recommended_duration", "x" * 101),
        ("estimated_spending_range", "x" * 101),
        ("connectivity_level", "x" * 51),
        ("predominant_audience_profile", "x" * 201),
    ],
)
def test_a_value_outside_the_api_limits_drops_only_that_fact(field, value) -> None:
    """review-2: the fact goes, the entity and its other columns stay (as free_entry in from_wire)."""
    raw = {"entities": [_entity(**{field: value}, tips="Chegue cedo.")]}
    entities, errors = parse_extraction(raw)
    assert len(entities) == 1 and getattr(entities[0].fields, field) is None
    assert entities[0].fields.tips.value == "Chegue cedo."
    assert len(errors) == 1 and field in errors[0]


def test_at_the_limit_is_accepted_and_pace_enum_values_pass() -> None:
    ok = _entity(
        recommended_duration="x" * 100,
        connectivity_level="x" * 50,
        predominant_audience_profile="x" * 200,
        pace_profile="equilibrado",
    )
    entities, errors = parse_extraction({"entities": [ok]})
    assert errors == [] and entities[0].fields.pace_profile.value == "equilibrado"


def test_seasonality_list_stays_a_list_and_empty_values_are_rejected() -> None:
    entities, _ = parse_extraction(
        {"entities": [_entity(seasonality=["jan a mar: chuva", "jul: seco"])]}
    )
    assert entities[0].fields.seasonality.value == ["jan a mar: chuva", "jul: seco"]
    _, errors = parse_extraction({"entities": [_entity(seasonality=[])]})
    assert errors


def test_one_bad_fact_does_not_drop_its_entity_nor_the_others() -> None:
    raw = {
        "entities": [
            _entity(pace_profile="rapido"),
            _entity("atrativo", curiosities="Tombada em 1940."),
        ]
    }
    entities, errors = parse_extraction(raw)
    assert [e.kind for e in entities] == ["destino", "atrativo"] and len(errors) == 1
    assert entities[0].fields.pace_profile is None


def test_an_entity_without_a_valid_name_is_still_dropped() -> None:
    bad = _entity("atrativo", curiosities="Fato.")
    bad["name"] = ""
    entities, errors = parse_extraction({"entities": [bad, _entity("atrativo", tips="Dica.")]})
    assert len(entities) == 1 and entities[0].fields.tips.value == "Dica."
    assert len(errors) == 1 and "name" in errors[0]


def test_several_bad_facts_are_each_dropped_and_reported() -> None:
    raw = {
        "entities": [
            _entity(pace_profile="x", connectivity_level="y" * 51, seasonality=[], tips="Ok.")
        ]
    }
    entities, errors = parse_extraction(raw)
    f = entities[0].fields
    assert (f.pace_profile, f.connectivity_level, f.seasonality) == (None, None, None)
    assert f.tips.value == "Ok." and len(errors) == 3


def test_unknown_columns_and_stability_hints_are_ignored() -> None:
    e = _entity("atrativo", curiosities="Fato.")
    e["fields"]["curiosities"]["stability"] = "volatil"  # the code decides, not the model
    e["fields"]["foo"] = {"value": "x", "evidence": "y"}
    entities, errors = parse_extraction({"entities": [e]})
    assert errors == [] and entities[0].fields.curiosities.value == "Fato."


def test_a_destination_column_on_an_attraction_is_not_read() -> None:
    entities, _ = parse_extraction({"entities": [_entity("atrativo", best_time_to_visit="verão")]})
    assert [d.field for d in claim_drafts(entities[0])] == []


def test_stability_is_fixed_per_column() -> None:
    for volatile in ("free_entry", "price", "opening_hours", "estimated_capacity",
                     "conservation_level", "safety_alerts"):  # fmt: skip
        assert stability_of(volatile) == "volatil"
    for stable in ("curiosities", "how_to_get_there", "local_infrastructure", "tips",
                   "accessibility", "best_time_to_visit", "seasonality", "pace_profile"):  # fmt: skip
        assert stability_of(stable) == "estavel"
    assert "safety_alerts" not in DESTINATION_PUSHED


def test_claim_drafts_cover_every_filled_column_with_its_stability() -> None:
    raw = _entity(
        "atrativo",
        curiosities="Fato.",
        opening_hours="Das 8h às 18h.",
        free_entry=True,
        price="R$ 10",
    )
    drafts = {d.field: d for d in claim_drafts(parse_extraction({"entities": [raw]})[0][0])}
    assert set(drafts) == {"curiosities", "opening_hours", "free_entry", "price"}
    assert drafts["free_entry"].value is True and drafts["free_entry"].stability == "volatil"
    assert (
        drafts["curiosities"].stability == "estavel" and drafts["curiosities"].evidence == "trecho"
    )


@pytest.mark.parametrize(
    "tips, expected",
    [
        ("Entrada R$ 10. A vista compensa o passeio.", "A vista compensa o passeio."),
        ("O pedágio de R$ 2 é cobrado na ponte. Evite o feriado.", "Evite o feriado."),
        ("Abre das 8h às 18h. Leve água.", "Leve água."),
        ("Funciona de terça a domingo, das 8:00 às 18:00. Vá cedo.", "Vá cedo."),
        ("Limite de 20 pessoas por dia. Chegue cedo.", "Chegue cedo."),
        ("São no máximo 6 pessoas por grupo. Leve calçado fechado.", "Leve calçado fechado."),
        (
            "A trilha leva 2 horas e é pesada. Use bastão.",
            "A trilha leva 2 horas e é pesada. Use bastão.",
        ),
        (
            "O Mercado dos Peixes tem preços acessíveis.",
            "O Mercado dos Peixes tem preços acessíveis.",
        ),
        ("Entrada R$ 10. Abre das 8h às 18h.", ""),
    ],
)
def test_tips_lose_prices_opening_hours_and_people_limits(tips, expected) -> None:
    assert strip_volatile_tips(tips) == expected


def test_a_tip_left_empty_by_the_clean_up_yields_no_claim() -> None:
    raw = _entity("atrativo", tips="Entrada R$ 10. Abre das 8h às 18h.", curiosities="Fato.")
    assert [d.field for d in claim_drafts(parse_extraction({"entities": [raw]})[0][0])] == [
        "curiosities"
    ]


# -- the wire schema of the strict extraction tool (fix-2) ---------------------------------

_UNSUPPORTED_IN_STRICT = {
    "oneOf", "minLength", "maxLength", "maxItems", "minimum", "maximum", "exclusiveMinimum",
    "exclusiveMaximum", "multipleOf", "discriminator",
}  # fmt: skip


def _walk(node, out):
    if isinstance(node, dict):
        out.append(node)
        for v in node.values():
            _walk(v, out)
    elif isinstance(node, list):
        for v in node:
            _walk(v, out)
    return out


def test_the_wire_schema_fits_strict_tool_use() -> None:
    """strict: true wants additionalProperties false + required on every object, none of the
    unsupported keywords, and stays under the request-wide caps (24 optional parameters, 16
    union-typed parameters) — over those the API answers 400 "Schema is too complex"."""
    schema = wire_json_schema()
    nodes = _walk(schema, [])
    objects = [n for n in nodes if n.get("type") == "object"]
    assert objects
    optional = unions = 0
    for obj in objects:
        assert obj.get("additionalProperties") is False, obj
        assert "required" in obj, obj
        optional += len(set(obj.get("properties", {})) - set(obj["required"]))
    for n in nodes:
        assert not _UNSUPPORTED_IN_STRICT & set(n), n
        unions += "anyOf" in n or isinstance(n.get("type"), list)
        if "minItems" in n:
            assert n["minItems"] in (0, 1)
    assert optional == 0 and unions == 0  # well under the 24 / 16 caps
    fact = next(o for o in objects if "field" in o.get("properties", {}))
    field_enum = set(fact["properties"]["field"]["enum"])
    assert {"curiosities", "pace_profile", "free_entry", "seasonality"} <= field_enum


def _wire(kind="atrativo", name="Pedra do Frade", municipio="Pancas", **facts):
    return {"entities": [{"kind": kind, "name": name, "municipio": municipio,
                          "facts": [{"field": f, "value": v, "evidence": "e"} for f, v in facts.items()]}]}  # fmt: skip


def test_from_wire_rebuilds_the_column_shape_parse_extraction_validates() -> None:
    entities, errors = parse_extraction(from_wire(_wire(curiosities="Tombada em 1940.")))
    assert errors == []
    assert entities[0].fields.curiosities.value == "Tombada em 1940."
    assert entities[0].fields.curiosities.evidence == "e"


def test_from_wire_types_free_entry_and_seasonality_and_empty_municipio() -> None:
    raw = from_wire(_wire(municipio="", free_entry="Sim"))
    assert raw["entities"][0]["municipio"] is None
    assert raw["entities"][0]["fields"]["free_entry"]["value"] is True
    assert (
        from_wire(_wire(free_entry="não"))["entities"][0]["fields"]["free_entry"]["value"] is False
    )
    assert "free_entry" not in from_wire(_wire(free_entry="depende"))["entities"][0]["fields"]
    dest = from_wire(
        _wire("destino", "Anchieta", "Anchieta", seasonality="out a jan: chuva; mai a ago: seco;")
    )
    assert dest["entities"][0]["fields"]["seasonality"]["value"] == [
        "out a jan: chuva",
        "mai a ago: seco",
    ]


def test_from_wire_keeps_the_first_of_a_repeated_column() -> None:
    raw = _wire(curiosities="Primeiro.")
    raw["entities"][0]["facts"].append(
        {"field": "curiosities", "value": "Segundo.", "evidence": "e"}
    )
    assert from_wire(raw)["entities"][0]["fields"]["curiosities"]["value"] == "Primeiro."


def test_from_wire_rejects_what_the_strict_schema_would_not_produce() -> None:
    with pytest.raises(WireError):
        from_wire({"entities": [{"kind": "atrativo", "name": "x"}]})  # facts missing
    with pytest.raises(WireError):
        from_wire({"entities": "nope"})


def test_the_api_limits_still_apply_after_the_wire() -> None:
    raw = from_wire(_wire("destino", "Anchieta", "Anchieta", pace_profile="moderado", tips="Ok."))
    entities, errors = parse_extraction(raw)
    assert entities[0].fields.pace_profile is None and entities[0].fields.tips.value == "Ok."
    assert len(errors) == 1 and "pace_profile" in errors[0]


def test_the_tool_description_states_the_api_limits_and_enum() -> None:
    from brave.domains.editorial.schema import wire_rules

    text = wire_rules()
    for column, rule in (
        ("recommended_duration", "100"),
        ("estimated_spending_range", "100"),
        ("predominant_audience_profile", "200"),
        ("connectivity_level", "50"),
    ):
        assert f"{column}: até {rule} caracteres" in text
    assert "pace_profile: lento | equilibrado | intenso" in text
    assert "free_entry: sim | não" in text and "seasonality" in text and ";" in text


# -- columns only the ``mtur`` source fills (the API accepts them; the LLM never writes them) --

MTUR_COLUMNS = ("description", "offer_type", "latitude", "longitude", "estimated_hotel_capacity")


def test_mtur_destination_columns_travel_with_the_api_limits() -> None:
    for column in MTUR_COLUMNS:
        assert column in DESTINATION_PUSHED
    entity = _entity(
        "destino",
        description="Texto longo da descrição.",
        offer_type="main",
        latitude=-12.97,
        longitude=-38.5,
        estimated_hotel_capacity=1349,
    )
    entities, errors = parse_extraction({"entities": [entity]})
    assert errors == []
    assert [d.field for d in claim_drafts(entities[0])] == list(MTUR_COLUMNS)
    for bad in (
        {"offer_type": "principal"},  # the API enum is main|complementary|support
        {"latitude": 91.0},
        {"longitude": -181.0},
        {"estimated_hotel_capacity": -1},
    ):
        entities, errors = parse_extraction({"entities": [_entity("destino", tips="Ok.", **bad)]})
        assert len(errors) == 1 and list(bad)[0] in errors[0]
        assert [d.field for d in claim_drafts(entities[0])] == ["tips"]


def test_the_extraction_tool_cannot_name_a_mtur_column() -> None:
    from brave.domains.editorial.schema import COLUMNS, wire_rules

    assert not set(MTUR_COLUMNS) & set(COLUMNS)
    assert "latitude" not in wire_rules() and "offer_type" not in wire_rules()


def test_the_mtur_description_is_context_never_a_pushed_column() -> None:
    """The Mtur's own text is stored (context for the destination copywriter) and never reaches
    the API; ``description`` does, written by ``copy_destino``."""
    from brave.domains.editorial.schema import COLUMNS

    entities, errors = parse_extraction(
        {"entities": [_entity("destino", mtur_description="Texto do Mtur.")]}
    )
    assert errors == [] and [d.field for d in claim_drafts(entities[0])] == ["mtur_description"]
    assert "mtur_description" not in DESTINATION_PUSHED and "mtur_description" not in COLUMNS
    assert "description" in DESTINATION_PUSHED


@pytest.mark.parametrize(
    "text",
    [
        "Siga pela BR-101 e admire as serras.",
        "Pela ES-060 o caminho margeia o mar.",
        "Pancas fica a 30 km de Colatina.",
        "Pegue a estrada de terra até o mirante.",
        "Use a saída 120 da rodovia.",
    ],
)
def test_access_instructions_are_operational_on_a_destination(text) -> None:
    from brave.domains.editorial.schema import states_access

    assert states_access(text)


@pytest.mark.parametrize(
    "text",
    [
        "O município tem 40 km de praias e mar calmo.",
        "A Rodovia do Sol margeia o litoral capixaba.",
        "O ponto de saída dos passeios fica na praça.",
        "A Pedra Azul chama para uma boa foto.",
        "Os Pontões Capixabas desenham o horizonte.",
    ],
)
def test_a_measure_a_road_name_or_a_departure_point_is_not_an_access_instruction(text) -> None:
    from brave.domains.editorial.schema import states_access

    assert not states_access(text)
