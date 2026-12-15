"""#193: the other names of an attraction (TA's, Google's, a steward's previous one) ride as aliases."""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from brave.core.mar.service import (
    attraction_aliases,
    build_push_payload,
    upsert_mar_snapshot,
)
from brave.core.models import RioRecord


@pytest.mark.parametrize(
    ("normalized", "expected"),
    [
        # Google replaced TA's English name: TA's becomes the alias.
        (
            {"name": "Juscelino Kubitschek Bridge", "google_name": "Ponte Juscelino Kubitschek"},
            ["Juscelino Kubitschek Bridge"],
        ),
        # Google's name differs from the published TA name.
        (
            {
                "name": "Acervo Cultural Santo Antonio Museu da Erva Mate",
                "google_name": "Museu da Erva Mate",
            },
            ["Museu da Erva Mate"],
        ),
        # Same name up to case, accent and punctuation: not an alias.
        ({"name": "Praia de Camburi", "google_name": "PRAIA DE CAMBURI"}, []),
        ({"name": "Aguas de Sao Pedro", "google_name": "Águas de São Pedro"}, []),
        # TA's name folds to the display name (dropped); Google names another thing (alias).
        (
            {"name": "Igreja Santo Antonio", "google_name": "Paróquia Santo Antônio"},
            ["Paróquia Santo Antônio"],
        ),
        # Nothing else known.
        ({"name": "Cachoeira da Toca"}, []),
        ({"name": "Cachoeira da Toca", "google_name": None, "nomes_anteriores": None}, []),
        ({"name": "Cachoeira da Toca", "google_name": "  ", "nomes_anteriores": ["", "  "]}, []),
        # A steward's previous names, in order, deduped against everything before.
        (
            {
                "name": "Cachoeira da Farofa",
                "google_name": "Cachoeira Farofa - Canela",
                "nomes_anteriores": [
                    "Farofa Waterfall",
                    "farofa  waterfall",
                    "Cachoeira da Farofa",
                ],
            },
            ["Cachoeira Farofa - Canela", "Farofa Waterfall"],
        ),
        # Whitespace is stripped.
        ({"name": "A", "nomes_anteriores": ["  Antigo  "]}, ["Antigo"]),
    ],
)
def test_attraction_aliases(normalized: dict, expected: list[str]) -> None:
    assert attraction_aliases(normalized) == expected


def test_attraction_aliases_cut_at_200_chars_before_deduping() -> None:
    long = "x" * 250
    # The API validates a string of at most 200: cut, and the cut copies are one alias.
    assert attraction_aliases(
        {"name": "Real", "google_name": long, "nomes_anteriores": [long]}
    ) == ["x" * 200]


def _rio(normalized: dict) -> RioRecord:
    return RioRecord(
        id=uuid.uuid4(),
        nascente_id=uuid.uuid4(),
        entity_type="attraction",
        canonical_key="tripadvisor:attraction:1",
        normalized=normalized,
        score=80.0,
    )


def _snapshot(rio: RioRecord):
    with patch("brave.core.mar.service._mar_repo") as repo:
        repo.get_active_by_source_ref.return_value = None
        return upsert_mar_snapshot(MagicMock(), rio)


def test_snapshot_carries_aliases_and_keeps_the_internal_keys_out() -> None:
    mar = _snapshot(
        _rio(
            {
                "name": "Juscelino Kubitschek Bridge",
                "google_name": "Ponte Juscelino Kubitschek",
                "nomes_anteriores": ["JK Bridge"],
            }
        )
    )
    assert mar.canonical["name"] == "Ponte Juscelino Kubitschek"
    assert mar.canonical["aliases"] == ["Juscelino Kubitschek Bridge", "JK Bridge"]
    assert "nomes_anteriores" not in mar.canonical and "google_name" not in mar.canonical


def test_snapshot_without_aliases_has_no_aliases_key() -> None:
    # The canonical of a record without aliases is unchanged: it is not superseded nor re-pushed.
    mar = _snapshot(_rio({"name": "Cachoeira da Toca", "google_name": "Cachoeira da Toca"}))
    assert "aliases" not in mar.canonical
    assert "nomes_anteriores" not in mar.canonical


def test_snapshot_of_a_destination_never_gets_aliases() -> None:
    rio = _rio({"name": "Porto Seguro", "google_name": "Outro"})
    rio.entity_type = "destination"
    assert "aliases" not in _snapshot(rio).canonical


def _mar(entity_type: str, canonical: dict) -> SimpleNamespace:
    return SimpleNamespace(
        push_hash=None,
        entity_type=entity_type,
        source_ref="tripadvisor:attraction:1",
        canonical=canonical,
        provenance={"score_breakdown": {}},
        reliability_score=80.0,
    )


@pytest.mark.parametrize("entity_type", ["attraction", "destination"])
def test_push_payload_carries_aliases_only_when_the_canonical_has_them(entity_type: str) -> None:
    rio = SimpleNamespace(uf="BA")
    with_aliases = build_push_payload(_mar(entity_type, {"name": "X", "aliases": ["Y", "Z"]}), rio)
    assert with_aliases["aliases"] == ["Y", "Z"]
    for canonical in ({"name": "X"}, {"name": "X", "aliases": []}, {"name": "X", "aliases": None}):
        assert "aliases" not in build_push_payload(_mar(entity_type, canonical), rio)
