"""build_push_payload carries the editorial attraction columns — only the filled stable ones —
and an attraction WITHOUT editorial data keeps today's payload byte for byte (same push_hash)."""

from __future__ import annotations

from types import SimpleNamespace

from brave.core.mar.publication import _digest
from brave.core.mar.service import build_push_payload

BASE = {"name": "Pedra do Frade", "municipio_id": "3205200", "lat": -20.1, "lon": -40.5}


def _mar(canonical: dict, push_hash: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        push_hash=push_hash,
        entity_type="attraction",
        source_ref="tripadvisor:attraction:1",
        canonical=canonical,
        provenance={"score_breakdown": {}},
        reliability_score=87.5,
    )


def test_filled_editorial_columns_ride_in_the_payload() -> None:
    editorial = {
        "curiosities": "Tombada em 1940.",
        "how_to_get_there": "Pela ES-060.",
        "tips": "Leve água.",
        "local_infrastructure": "Tem banheiro.",
        "accessibility": "Rampa na entrada.",
    }
    payload = build_push_payload(_mar({**BASE, "editorial": editorial}), None)
    for key, value in editorial.items():
        assert payload[key] == value
    assert "editorial" not in payload  # the namespace never leaks as a key


def test_only_the_filled_columns_are_sent_when_the_api_holds_nothing_yet() -> None:
    payload = build_push_payload(
        _mar(
            {
                **BASE,
                "editorial": {
                    "curiosities": "Fato.",
                    "tips": "",
                    "accessibility": "  ",
                    "how_to_get_there": None,
                },
            }
        ),
        None,
    )
    assert payload["curiosities"] == "Fato."
    assert not {"tips", "accessibility", "how_to_get_there", "local_infrastructure"} & set(payload)


def test_a_tombstone_is_listed_in_editorial_cleared_once_the_api_holds_a_copy() -> None:
    canonical = {
        **BASE,
        "editorial": {
            "tips": None,
            "how_to_get_there": None,
            "curiosities": "Fato.",
            "accessibility": "",
            "price": None,  # not a pushed column: never listed
        },
    }
    sent = build_push_payload(_mar(canonical, push_hash="abc"), None)
    assert sent["editorial_cleared"] == ["how_to_get_there", "tips"]  # sorted
    assert not {"tips", "how_to_get_there"} & set(sent)  # never an explicit null on the column
    assert sent["curiosities"] == "Fato."
    assert "accessibility" not in sent  # blank is not a tombstone

    never_pushed = build_push_payload(_mar(canonical), None)
    assert "editorial_cleared" not in never_pushed  # nothing on the API to clear
    assert not {"tips", "how_to_get_there"} & set(never_pushed)
    assert never_pushed["curiosities"] == "Fato."


def test_a_column_with_text_is_never_listed_as_cleared() -> None:
    editorial = {"tips": "Dica.", "curiosities": None}
    sent = build_push_payload(_mar({**BASE, "editorial": editorial}, push_hash="abc"), None)
    assert sent["tips"] == "Dica." and sent["editorial_cleared"] == ["curiosities"]
    no_tombstone = build_push_payload(_mar({**BASE, "editorial": {"tips": "Dica."}}, "abc"), None)
    assert "editorial_cleared" not in no_tombstone


def test_volatile_or_unknown_editorial_keys_are_never_pushed() -> None:
    editorial = {
        "curiosities": "Fato.",
        "price": "R$ 10",
        "opening_hours": "8h",
        "free_entry": True,
        "safety_alerts": "x",
    }
    payload = build_push_payload(_mar({**BASE, "editorial": editorial}), None)
    assert payload["curiosities"] == "Fato."
    assert "price" not in payload and "free_entry" not in payload and "safety_alerts" not in payload
    assert "opening_hours" not in payload  # only a parsed Google hours map may fill this key


def test_an_attraction_without_editorial_has_the_same_payload_and_hash_as_before() -> None:
    without = build_push_payload(_mar(dict(BASE)), None)
    for empty in ({}, None):
        with_empty = build_push_payload(_mar({**BASE, "editorial": empty}), None)
        assert with_empty == without
        assert _digest(with_empty) == _digest(without)
    with_hash = build_push_payload(_mar(dict(BASE), push_hash="abc"), None)
    assert with_hash == without  # a pushed attraction with no editorial: still untouched
    assert not {
        "curiosities",
        "tips",
        "how_to_get_there",
        "local_infrastructure",
        "accessibility",
    } & set(without)


def test_destination_payload_is_untouched() -> None:
    mar = SimpleNamespace(
        entity_type="destination",
        source_ref="ibge:ES:3205200",
        canonical={"name": "Vila Velha", "ibge_code": "3205200", "editorial": {"curiosities": "x"}},
        provenance={"score_breakdown": {}},
        reliability_score=80,
    )
    assert "curiosities" not in build_push_payload(mar, None)


# -- the destination outbox (editorial_destinations) ------------------------------------------


def _destination(fields: dict, push_hash: str | None = None):
    from brave.core.models import EditorialDestination

    return EditorialDestination(
        source_ref="ibge:ES:3200409", uf="ES", municipio_ibge="3200409", tourist_name="Anchieta",
        fields=fields, push_hash=push_hash,
    )  # fmt: skip


def test_a_destination_tombstone_already_sent_rides_in_editorial_cleared_never_as_null() -> None:
    from brave.core.mar.publication import editorial_destination_payload

    fields = {"tips": None, "connectivity_level": "Telefonia: Boa", "how_to_get_there": None}
    p = editorial_destination_payload(
        _destination(fields, push_hash="already-pushed"), cleared_enabled=True
    )

    assert p["editorial_cleared"] == ["how_to_get_there", "tips"]  # sorted
    assert p["connectivity_level"] == "Telefonia: Boa"
    assert None not in p.values() and not {"how_to_get_there", "tips"} & set(p)


def test_destination_tombstones_stay_out_until_the_api_accepts_editorial_cleared() -> None:
    """norteia-api#306: until the destination ingest takes editorial_cleared, the key is off
    (editorial_destination_cleared_enabled False): not in the payload, so not in its digest."""
    from brave.core.mar.publication import _digest, editorial_destination_payload

    row = _destination({"tips": None, "pace_profile": "lento"}, push_hash="already-pushed")
    off = editorial_destination_payload(row)
    assert "editorial_cleared" not in off and "tips" not in off
    on = editorial_destination_payload(row, cleared_enabled=True)
    assert on["editorial_cleared"] == ["tips"] and _digest(on) != _digest(off)


def test_a_destination_never_sent_has_nothing_to_clear() -> None:
    from brave.core.mar.publication import editorial_destination_payload

    never = editorial_destination_payload(
        _destination({"tips": None, "pace_profile": "lento"}), cleared_enabled=True
    )
    assert "editorial_cleared" not in never and "tips" not in never
    nothing = editorial_destination_payload(
        _destination({"pace_profile": "lento"}, "h"), cleared_enabled=True
    )
    assert "editorial_cleared" not in nothing  # only when not empty
