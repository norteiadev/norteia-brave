"""Editorial source ``copy_destino`` against the test DB (SAVEPOINT, rolled back): the destination
copywriter reads the Mtur rows of a município, searches, writes, gates, and stores the text as a
``description`` claim. Search and model are fakes here (and real clients over respx for the cost
guard / llm_generations test): nothing leaves the machine. UF "ZZ"."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, date, datetime, timedelta

import fakeredis
import httpx
import pytest
import respx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from brave.clients.parallel import PARALLEL_SEARCH_URL, ParallelSearch
from brave.core.mar.publication import editorial_destination_payload
from brave.core.models import (
    EditorialClaim,
    EditorialDestination,
    EditorialDocument,
    EditorialDocumentVersion,
    LLMGeneration,
    Municipio,
)
from brave.domains.editorial import destino_copy as dc
from brave.domains.editorial.resolver import resolve_uf
from brave.observability.cost_guard import _daily_key
from brave.shared.exceptions import CostGuardError

pytestmark = pytest.mark.integration

UF = "ZZ"
IBGE, OTHER = "9990001", "9990002"
TODAY = date(2026, 12, 1)
MODEL = "gemini-3.5-flash-lite"

SEED_ROW = {
    "codigo_ibge": IBGE,
    "municipio_destino": "Pancas",
    "estado_uf": UF,
    "regiao_turistica": "Região dos Imigrantes",
    "categoria_turistica": "Oferta Principal",
    "tags_destino": '["Aventura","Ecoturismo"]',
    "descricao": "Pancas tem a Pedra do Camelo e o Monumento Natural dos Pontões Capixabas.",
}
RAW_ROW = {
    "UF": UF,
    "Código IBGE": IBGE,
    "Município": "Pancas",
    "Aeroporto": "Não",
    "Principal forma de acesso ao(s) destino(s) turístico(s)": "Rodovia",
    "Situação atual da Sinalização Turística": "Precária",
    "Centro de Atendimento ao Turista": "",
    "Possui guias e/ou condutores de turismo": "Sim",
    "Principais atrativos turísticos do município": "- Pedra do Camelo\n- Pontões Capixabas",
}
FONTES = [
    {
        "url": "https://turismo.es.gov.br/pancas",
        "title": "Pancas",
        "excerpts": ["Pancas, no noroeste capixaba, é conhecida pelos Pontões Capixabas."],
    }
]
GOOD = (
    "Pancas fica no noroeste capixaba e encanta quem gosta de natureza. Os Pontões Capixabas "
    "desenham o horizonte, e a Pedra do Camelo chama para uma boa foto."
)


@pytest.fixture
def session(db_engine):
    conn = db_engine.connect()
    outer = conn.begin()
    s = Session(bind=conn, join_transaction_mode="create_savepoint")
    s.add_all(
        [
            Municipio(ibge_code=IBGE, nome="Pancas", uf=UF, lat=-19.2, lng=-40.8),
            Municipio(ibge_code=OTHER, nome="Colatina", uf=UF, lat=-19.5, lng=-40.6),
        ]
    )
    s.flush()
    try:
        yield s
    finally:
        s.close()
        outer.rollback()
        conn.close()


def mtur_doc(s, url: str, row: dict, *, fetched: datetime | None = None) -> EditorialDocument:
    body = json.dumps(row, ensure_ascii=False, sort_keys=True)
    d = EditorialDocument(
        url=url, source="mtur", uf=UF, published_time=date(2026, 4, 9),
        content_hash=uuid.uuid4().hex, body_text=body, kml_points=[],
        fetched_at=fetched or datetime.now(UTC), extracted_at=datetime.now(UTC),
    )  # fmt: skip
    s.add(d)
    s.flush()
    return d


def seed(s, ibge=IBGE, row=None, **kw) -> EditorialDocument:
    """The Mtur seed document of ``ibge`` with a live claim (as the importer leaves it)."""
    d = mtur_doc(s, f"mtur://destinos_seed/{ibge}", row or {**SEED_ROW, "codigo_ibge": ibge}, **kw)
    s.add(
        EditorialClaim(
            id=uuid.uuid4(),
            document_url=d.url,
            source="mtur",
            entity_kind="destino",
            entity_name="Pancas",
            municipio_text="Pancas",
            canonical_key=ibge,
            match_method="direct",
            field="offer_type",
            value="main",
            stability="estavel",
            evidence="x",
            published_time=d.published_time,
            status="matched",
        )  # fmt: skip
    )
    s.flush()
    return d


class FakeSearch:
    def __init__(self, results=FONTES) -> None:
        self.results = results
        self.calls: list[tuple[list[str], str]] = []

    async def search(self, queries, objective):
        self.calls.append((queries, objective))
        return ParallelSearch(
            search_id="s1", mode="turbo", objective=objective, queries=list(queries),
            results=self.results, usage=None, warnings=None, usd=0.001, latency_ms=1,
        )  # fmt: skip


class FakeLLM:
    def __init__(self, text: str = GOOD) -> None:
        self.text = text
        self.calls: list[dict] = []

    async def generate(self, messages, model, *, system=None, tools=None, response_schema=None):
        self.calls.append({"messages": messages, "model": model, "system": system, "tools": tools})
        return self.text


def run(s, llm, search, targets):
    return asyncio.run(dc.fill(s, llm, search, model=MODEL, targets=targets, today=TODAY))


def live_claims(s, url):
    return s.scalars(
        select(EditorialClaim).where(
            EditorialClaim.document_url == url, EditorialClaim.status != "superseded"
        )
    ).all()


def test_a_destination_with_mtur_rows_gets_a_description_that_reaches_the_payload(session) -> None:
    seed(session)
    mtur_doc(session, f"mtur://relatorio_raw/{IBGE}", RAW_ROW)

    targets = dc.pending_destinos(session, UF)
    assert [(t.ibge, t.nome) for t in targets] == [(IBGE, "Pancas")]
    context = targets[0].context
    assert context["Descrição do Mtur (autodeclarada pelo município)"] == SEED_ROW["descricao"]
    assert context["Segmentos turísticos"] == "Aventura, Ecoturismo"
    assert context["Região turística"] == "Região dos Imigrantes"
    assert context["Principais atrativos (lista do Mtur)"] == "Pedra do Camelo; Pontões Capixabas"
    assert context["Sinalização turística"] == "Precária" and context["Guias de turismo"] == "Sim"
    assert "Centro de Atendimento ao Turista" not in context  # empty: left out

    llm, search = FakeLLM(), FakeSearch()
    result = run(session, llm, search, targets)

    assert (result.destinos, result.written, dict(result.rejected), result.failed) == (1, 1, {}, 0)
    assert llm.calls[0]["model"] == MODEL and llm.calls[0]["tools"] is None
    prompt = llm.calls[0]["messages"][0]["content"]
    assert SEED_ROW["descricao"] in prompt and "Pontões Capixabas" in prompt
    assert "turismo.es.gov.br/pancas" in prompt
    url = f"copy://destino/{IBGE}"
    doc = session.get(EditorialDocument, url)
    assert (doc.source, doc.uf, doc.published_time) == ("copy_destino", UF, TODAY)
    version = session.get(EditorialDocumentVersion, doc.current_version_id)
    stored = json.loads(version.html)
    assert stored["text"] == GOOD and stored["verdict"] == "ok" and stored["model"] == MODEL
    assert stored["search"]["results"] == FONTES and SEED_ROW["descricao"] in stored["prompt"]
    (claim,) = live_claims(session, url)
    assert (claim.field, claim.value, claim.status, claim.match_method, claim.canonical_key) == (
        "description", GOOD, "matched", "direct", IBGE,
    )  # fmt: skip
    assert (claim.source, claim.entity_kind, claim.published_time) == (
        "copy_destino",
        "destino",
        TODAY,
    )

    resolve_uf(session, UF, today=TODAY, sources=["mtur", "copy_destino"])
    payload = editorial_destination_payload(session.get(EditorialDestination, f"ibge:{UF}:{IBGE}"))
    assert payload["description"] == GOOD and "mtur_description" not in payload

    assert dc.pending_destinos(session, UF) == []  # a live description: nothing to do


@pytest.mark.parametrize(
    "text,motivo",
    [
        # concrete claims the context does not hold: a year and a proper name
        ("Pancas foi fundada em 1872 por Joaquim Ferreira Lima, que ergueu a Igreja Matriz Velha.",
         "nao_fundamentada"),
        ("Pancas recebe visitantes nos Pontões Capixabas. Entrada a R$ 20 por pessoa.",
         "dado_operacional"),
        ("Os Pontões Capixabas abrem das 8h às 17h para quem quer caminhar.", "dado_operacional"),
        ("Ligue (27) 3333-4444 para reservar a visita aos Pontões Capixabas.", "dado_operacional"),
        ("", "vazio"),
        # access instructions are operational data too
        ("Siga pela BR-259 até Pancas e veja os Pontões Capixabas.", "dado_operacional"),
        # 13 words in a row of the Mtur's own text: a copy, not a rewrite
        ("Pancas tem a Pedra do Camelo e o Monumento Natural dos Pontões Capixabas, um convite.",
         "copied"),
    ],
)  # fmt: skip
def test_a_text_the_gate_rejects_never_becomes_a_claim(session, text, motivo) -> None:
    seed(session)
    targets = dc.pending_destinos(session, UF)
    result = run(session, FakeLLM(text), FakeSearch(), targets)

    assert (result.written, dict(result.rejected)) == (0, {motivo: 1})
    url = f"copy://destino/{IBGE}"
    assert live_claims(session, url) == []
    doc = session.get(EditorialDocument, url)
    stored = json.loads(session.get(EditorialDocumentVersion, doc.current_version_id).html)
    assert stored["verdict"] == motivo and doc.error == motivo  # recorded, for review


def test_no_source_naming_the_town_and_no_mtur_text_means_no_model_call(session) -> None:
    seed(session, row={**SEED_ROW, "descricao": ""})
    llm = FakeLLM()
    unrelated = [{"url": "https://x.example", "title": "x", "excerpts": ["Outra cidade."]}]
    result = run(session, llm, FakeSearch(unrelated), dc.pending_destinos(session, UF))
    assert dict(result.rejected) == {"sem_contexto": 1} and llm.calls == []


def test_a_rejected_run_keeps_the_previous_description_and_a_new_run_supersedes_it(session) -> None:
    seed(session)
    url = f"copy://destino/{IBGE}"
    run(session, FakeLLM(), FakeSearch(), dc.pending_destinos(session, UF))
    first = live_claims(session, url)

    # a rejected regeneration leaves the live description alone
    target = dc.destino_target(session, IBGE)
    run(session, FakeLLM("Fundada em 1872 por Joaquim Ferreira Lima."), FakeSearch(), [target])
    assert live_claims(session, url) == first

    newer = GOOD + " Leve calçado confortável."
    run(session, FakeLLM(newer), FakeSearch(), [target])
    (live,) = live_claims(session, url)
    assert live.value == newer
    rows = session.scalars(select(EditorialClaim).where(EditorialClaim.document_url == url)).all()
    assert len(rows) == 2 and {c.status for c in rows} == {"matched", "superseded"}
    versions = session.scalar(
        select(func.count())
        .select_from(EditorialDocumentVersion)
        .where(EditorialDocumentVersion.document_url == url)
    )
    assert versions == 3  # every run kept, nothing deleted


def test_a_newer_mtur_row_makes_the_destination_pending_again(session) -> None:
    d = seed(session, fetched=datetime.now(UTC) - timedelta(days=2))
    seed(session, OTHER)
    run(session, FakeLLM(), FakeSearch(), dc.pending_destinos(session, UF, limit=1))
    assert [t.ibge for t in dc.pending_destinos(session, UF)] == [OTHER]

    d.fetched_at = datetime.now(UTC) + timedelta(minutes=1)  # the Mtur row changed after the copy
    session.flush()
    assert [t.ibge for t in dc.pending_destinos(session, UF)] == [IBGE, OTHER]


def test_a_retired_seed_row_is_not_a_candidate(session) -> None:
    """A seed row that left the file has its claims superseded (the importer never deletes):
    its destination is not described from it."""
    d = seed(session)
    seed(session, OTHER)
    now = datetime.now(UTC)
    for c in session.scalars(select(EditorialClaim).where(EditorialClaim.document_url == d.url)):
        c.status, c.superseded_at, c.superseded_from_status = "superseded", now, c.status
    session.flush()
    assert [t.ibge for t in dc.pending_destinos(session, UF)] == [OTHER]


def test_a_rejected_destination_is_not_paid_again_until_its_seed_changes(session) -> None:
    d = seed(session, fetched=datetime.now(UTC) - timedelta(days=2))
    rejected = FakeLLM("Fundada em 1872 por Joaquim Ferreira Lima.")
    run(session, rejected, FakeSearch(), dc.pending_destinos(session, UF))
    assert dc.pending_destinos(session, UF) == []  # rejected for this seed version

    d.fetched_at = datetime.now(UTC) + timedelta(minutes=1)  # the Mtur row changed
    session.flush()
    assert [t.ibge for t in dc.pending_destinos(session, UF)] == [IBGE]


def test_a_rejected_run_does_not_hide_a_seed_change_from_an_older_description(session) -> None:
    """The description is up to date when the live claim is newer than the seed row; a rejected
    attempt (a new version) is not that claim. Once rejected for the new seed, it waits for the
    next seed change before paying again."""
    d = seed(session, fetched=datetime.now(UTC) - timedelta(days=2))
    run(session, FakeLLM(), FakeSearch(), dc.pending_destinos(session, UF))  # a description
    (described,) = live_claims(session, f"copy://destino/{IBGE}")
    described.created_at = datetime.now(UTC) - timedelta(days=1)  # written yesterday...
    d.fetched_at = datetime.now(UTC) - timedelta(hours=1)  # ...the seed changed an hour ago
    session.flush()
    assert [t.ibge for t in dc.pending_destinos(session, UF)] == [IBGE]

    target = dc.destino_target(session, IBGE)
    run(session, FakeLLM("Fundada em 1872 por Joaquim Ferreira Lima."), FakeSearch(), [target])
    assert dc.pending_destinos(session, UF) == []  # not paid again for the same seed

    d.fetched_at = datetime.now(UTC) + timedelta(minutes=5)  # and changes again
    session.flush()
    assert [t.ibge for t in dc.pending_destinos(session, UF)] == [IBGE]


GEMINI_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"
)


@pytest.fixture
def real_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real clients refuse to build offline; the network is mocked, not the guard."""
    monkeypatch.setenv("RUN_REAL_EXTERNALS", "true")
    monkeypatch.setenv("BRAVE_LLM_OPENROUTER_API_KEY", "test-openrouter")
    monkeypatch.setenv("BRAVE_LLM_ANTHROPIC_API_KEY", "test-anthropic")
    monkeypatch.setenv("BRAVE_LLM_GEMINI_API_KEY", "test-gemini")


def _real_clients(session, redis):
    from brave.clients.llm import RealLLMClient
    from brave.clients.parallel import RealParallelClient
    from brave.config.settings import LLMConfig

    cfg = LLMConfig()
    llm = RealLLMClient(config=cfg, redis_client=redis, session=session, lane=dc.LANE)
    return llm, RealParallelClient("test-parallel", redis_client=redis, llm_config=cfg), cfg


@respx.mock
def test_real_clients_go_through_the_cost_guard_and_llm_generations(session, real_env) -> None:
    respx.post(PARALLEL_SEARCH_URL).mock(
        return_value=httpx.Response(
            200, json={"search_id": "s1", "results": FONTES, "usage": [], "warnings": None}
        )
    )
    respx.post(GEMINI_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {"role": "model", "parts": [{"text": GOOD}]},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 4000,
                    "candidatesTokenCount": 400,
                    "serviceTier": "flex",
                },  # fmt: skip
            },
        )
    )
    seed(session)
    redis = fakeredis.FakeRedis()
    llm, search, cfg = _real_clients(session, redis)

    result = run(session, llm, search, dc.pending_destinos(session, UF))

    assert result.written == 1
    gemini = (4000 * 0.15 + 400 * 1.25) / 1_000_000  # Flex rates of gemini-3.5-flash-lite
    assert float(redis.get(_daily_key())) == pytest.approx(0.001 + gemini)
    (gen,) = session.scalars(select(LLMGeneration).where(LLMGeneration.lane == dc.LANE)).all()
    assert gen.model_slug == MODEL

    # the daily budget spent: the next destination is refused before any call, nothing stored
    redis.set(_daily_key(), cfg.usd_daily_budget + 1)
    seed(session, OTHER)
    with pytest.raises(CostGuardError):
        run(session, llm, search, [dc.destino_target(session, OTHER)])
    assert session.get(EditorialDocument, f"copy://destino/{OTHER}") is None


def test_the_script_apply_writes_only_copy_destino_rows_never_the_destination_outbox(
    session, monkeypatch, capsys
) -> None:
    """Incident 2026-12-01: resolve_uf commits, and a resolve run by surprise filled the outbox
    the beat pushed. --apply stores documents, versions and claims; resolving is a separate,
    explicit step (scripts/editorial_resolve.py)."""
    import importlib.util
    from pathlib import Path

    from brave.config.settings import AppConfig

    path = Path(__file__).resolve().parents[2] / "scripts" / "destino_copy.py"
    spec = importlib.util.spec_from_file_location("destino_copy_script_apply", path)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)

    class Bag:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def llm(self, lane, session=None):
            return FakeLLM()

        def parallel(self):
            return FakeSearch()

    seed(session)
    monkeypatch.setattr(cli, "_get_session", lambda: (session, None))
    from brave.config.settings import LLMConfig

    cfg = AppConfig(
        run_real_externals=True, llm=LLMConfig(gemini_api_key="k"), parallel_api_key="k"
    )
    monkeypatch.setattr(cli, "_effective_config", lambda s: cfg)
    monkeypatch.setattr(cli, "clients_for", lambda cfg: Bag())

    assert cli.main(["--uf", UF, "--apply"]) == 0

    assert live_claims(session, f"copy://destino/{IBGE}")  # the description claim was written
    outbox = session.scalars(
        select(EditorialDestination).where(EditorialDestination.uf == UF)
    ).all()
    assert outbox == []  # ...and nothing reached the destination outbox
    out = capsys.readouterr().out
    assert "scripts/editorial_resolve.py --uf ZZ" in out  # the next, explicit step
