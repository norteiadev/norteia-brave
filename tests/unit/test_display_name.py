"""AJ-17: the attraction's published name prefers Google's pt-BR name over TA's English leak."""

import pytest

from brave.core.mar.service import display_name


@pytest.mark.parametrize(
    ("ta", "google", "expected"),
    [
        # TA leaked an English translation; Google has the Portuguese name.
        ("Juscelino Kubitschek Bridge", "Ponte Juscelino Kubitschek", "Ponte Juscelino Kubitschek"),
        ("Flamengo Museum", "Museu do Flamengo", "Museu do Flamengo"),
        ("Archdiocese Of Belem do Para", "Arquidiocese de Belém", "Arquidiocese de Belém"),
        # Same name, TA lost the accents.
        ("Aguas de Sao Pedro", "Águas de São Pedro", "Águas de São Pedro"),
        ("Lapa Doce Cave", "Gruta da Lapa Doce", "Gruta da Lapa Doce"),
        # A proper name in English stays: Google calls it the same.
        ("Beach Park", "Beach Park", "Beach Park"),
        # Google names another thing (no shared proper word): TA's stays.
        ("Farofa Waterfall", "Restaurante Serra Verde", "Farofa Waterfall"),
        # Different names: TA's stays, with Google's accents on the same words.
        ("Igreja Santo Antonio", "Paróquia Santo Antônio", "Igreja Santo Antônio"),
        (
            "Igreja Matriz Sao Jose do Avai",
            "Matriz São José do Avahy",
            "Igreja Matriz São José do Avai",
        ),
        # A casing-only difference is not a fix.
        ("Praia de Camburi", "PRAIA DE CAMBURI", "Praia de Camburi"),
        # Portuguese TA name: untouched, whatever Google says.
        ("Cachoeira da Toca", "Cachoeira da Toca - Canela", "Cachoeira da Toca"),
        # No Google name yet.
        ("Juscelino Kubitschek Bridge", None, "Juscelino Kubitschek Bridge"),
    ],
)
def test_display_name(ta: str, google: str | None, expected: str) -> None:
    assert display_name({"name": ta, "google_name": google}) == expected


def test_snapshot_publishes_display_name_and_keeps_google_name_internal() -> None:
    import uuid
    from unittest.mock import MagicMock, patch

    from brave.core.mar.service import upsert_mar_snapshot
    from brave.core.models import RioRecord

    rio = RioRecord(
        id=uuid.uuid4(),
        nascente_id=uuid.uuid4(),
        entity_type="attraction",
        canonical_key="tripadvisor:attraction:2349433",
        normalized={
            "name": "Juscelino Kubitschek Bridge",
            "google_name": "Ponte Juscelino Kubitschek",
        },
        score=80.0,
    )
    with patch("brave.core.mar.service._mar_repo") as repo:
        repo.get_active_by_source_ref.return_value = None
        mar = upsert_mar_snapshot(MagicMock(), rio)
    assert mar.canonical["name"] == "Ponte Juscelino Kubitschek"
    assert "google_name" not in mar.canonical
