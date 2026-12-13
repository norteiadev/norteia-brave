"""AJ-17: an atrativo whose published name still carries an English term waits in the DLQ
(``nome_em_ingles``) until Google's name fixes it or a steward accepts it."""

import uuid

import pytest

from brave.config.settings import ScoreConfig
from brave.core.models import RioRecord
from brave.core.rio.routing import route_by_score

# 30+20+20+15 = 85 → mar on the score alone.
_SCORE_MAR = {
    "origem_value": 100.0,
    "completude_value": 100.0,
    "corroboracao_value": 100.0,
    "atualidade_value": 100.0,
}


def _rio(entity_type: str = "attraction", routing: str = "in_progress", **normalized) -> RioRecord:
    return RioRecord(
        id=uuid.uuid4(),
        nascente_id=uuid.uuid4(),
        entity_type=entity_type,
        uf="BA",
        canonical_key=f"tripadvisor:attraction:{uuid.uuid4().hex}",
        routing=routing,
        normalized={**_SCORE_MAR, **normalized},
    )


def _route(rio: RioRecord, **kwargs) -> tuple[str, str | None]:
    route_by_score(None, rio, ScoreConfig(), **kwargs)
    return rio.routing, rio.dlq_reason


def test_english_name_without_google_name_is_held_for_review() -> None:
    assert _route(_rio(name="Farofa Waterfall")) == ("dlq", "nome_em_ingles")


def test_google_name_that_fixes_it_releases_the_record() -> None:
    rio = _rio(name="Juscelino Kubitschek Bridge")
    assert _route(rio) == ("dlq", "nome_em_ingles")

    rio.normalized = {**rio.normalized, "google_name": "Ponte Juscelino Kubitschek"}

    assert _route(rio) == ("mar", None)


def test_portuguese_name_routes_as_before() -> None:
    assert _route(_rio(name="Cachoeira da Farofa")) == ("mar", None)


def test_acceptance_holds_only_for_the_accepted_name() -> None:
    rio = _rio(name="Beach Park", nome_aceito="Beach Park")
    assert _route(rio) == ("mar", None)

    rio.normalized = {**rio.normalized, "name": "Beach Park Waterfall"}

    assert _route(rio) == ("dlq", "nome_em_ingles")


def test_destino_is_never_held() -> None:
    assert _route(_rio("destination", name="Morro of the Beach")) == ("mar", None)


def test_promotion_override_does_not_skip_the_name_review() -> None:
    """Bulk promotion re-scores with override_verdicts: it must not publish an English name."""
    assert _route(_rio(name="Farofa Waterfall"), override_verdicts=True) == (
        "dlq",
        "nome_em_ingles",
    )


@pytest.mark.parametrize(
    ("routing", "reason"),
    [("descarte", "places_closed"), ("dlq", "steward_sent_to_review")],
)
def test_gate_never_replaces_a_descarte_or_sticky_verdict(routing: str, reason: str) -> None:
    rio = _rio(routing=routing, name="Farofa Waterfall")
    rio.dlq_reason = reason

    assert _route(rio) == (routing, reason)


def test_gate_leaves_a_low_score_on_the_score_reason() -> None:
    rio = _rio(name="Farofa Waterfall", origem_value=10.0, completude_value=0.0)

    routing, reason = _route(rio)

    assert routing == "dlq" and reason.startswith("score=")


def test_released_no_recent_reviews_still_goes_through_the_name_review() -> None:
    from datetime import UTC, datetime

    rio = _rio(
        routing="dlq",
        name="Farofa Waterfall",
        most_recent_review_at=datetime.now(UTC).isoformat(),
    )
    rio.dlq_reason = "no_recent_reviews"

    assert _route(rio) == ("dlq", "nome_em_ingles")


def test_holding_the_record_logs_it_once_with_its_name() -> None:
    from unittest.mock import MagicMock

    session = MagicMock()
    rio = _rio(name="Farofa Waterfall")

    route_by_score(session, rio, ScoreConfig())
    route_by_score(session, rio, ScoreConfig())  # already held: no second entry

    [call] = session.add.call_args_list
    event = call.args[0]
    assert (event.stage, event.status, event.rio_id) == ("routed", "fail", rio.id)
    assert event.source_ref == rio.canonical_key and event.source == "tripadvisor"
    assert event.message == (
        "Nome com termo em inglês: “Farofa Waterfall”. Corrija o nome ou aceite como está."
    )
    assert event.data["dlq_reason"] == "nome_em_ingles"


def test_accepted_name_stays_internal_to_brave() -> None:
    from unittest.mock import MagicMock, patch

    from brave.core.mar.service import build_push_payload, upsert_mar_snapshot

    rio = _rio(routing="mar", name="Beach Park", nome_aceito="Beach Park")
    rio.score = 85.0
    with patch("brave.core.mar.service._mar_repo") as repo:
        repo.get_active_by_source_ref.return_value = None
        mar = upsert_mar_snapshot(MagicMock(), rio)

    assert mar.canonical["name"] == "Beach Park"
    assert "nome_aceito" not in mar.canonical
    assert "nome_aceito" not in str(build_push_payload(mar, rio))


def test_a_new_record_held_for_review_logs_one_routed_event() -> None:
    from unittest.mock import MagicMock, patch

    import brave.core.rio.routing as routing
    from brave.core.models import NascenteRecord

    nascente = NascenteRecord(
        id=uuid.uuid4(),
        source="tripadvisor",
        source_ref="tripadvisor:attraction:1",
        entity_type="attraction",
        uf="BA",
        payload={"name": "Farofa Waterfall", **_SCORE_MAR},
        content_hash="deadbeef",
    )
    repo = MagicMock()
    repo.get_by_canonical_key.return_value = None
    with (
        patch.object(routing, "_rio_repo", repo),
        patch.object(routing, "find_duplicate", return_value=None),
        patch.object(routing, "record_event") as record_event,
    ):
        rio = routing.process_nascente_record(MagicMock(), nascente, ScoreConfig())

    assert rio.dlq_reason == "nome_em_ingles"
    [routed] = [c.kwargs for c in record_event.call_args_list if c.kwargs["stage"] == "routed"]
    assert "Farofa Waterfall" in routed["message"]


def test_cave_opening_a_name_is_portuguese_for_a_wine_cellar() -> None:
    assert _route(_rio(name="Cave Geisse")) == ("mar", None)


def test_cave_closing_a_name_is_english() -> None:
    assert _route(_rio(name="Lapa Doce Cave")) == ("dlq", "nome_em_ingles")
    assert _route(_rio(name="Lapa Doce Cave", google_name="Gruta da Lapa Doce")) == ("mar", None)
