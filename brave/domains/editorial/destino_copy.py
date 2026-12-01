"""Editorial source ``copy_destino``: the destination ``description`` in the Norteia voice.

The Mtur's own text of a município (``mtur_description``) is self-declared and never goes to the
API (user decision 2026-12-01): this copywriter writes the description that does, in the same
cascade as the atrativo copywriter (brave.domains.places.copywriter):

  1. context from the live Mtur rows of the IBGE (the seed: the Mtur text, segments, region; the
     RAW report: airport, access, signage, CAT, guides, the main attractions list);
  2. one Parallel ``/v1/search`` (both queries in one billed request);
  3. input gate: a search that never names the town is dropped; with no Mtur text either, the
     model is not called (``sem_contexto``);
  4. one Gemini call, no tool (``destino_copy_model``, default the cascade writer's slug);
  5. output gates: no operational data (price, hours, people limit, contact, access
     instructions), no copy of the Mtur's own text (10+ words in a row: schema.is_copied), and
     the groundedness of the concrete claims against everything the model was given.

Storage reuses the editorial lane: one ``editorial_documents`` row per destination,
``copy://destino/<ibge>``, source ``copy_destino``; each run is a new version holding the whole
record (model, search, prompt, text, verdict). A text that passes is a ``description`` claim,
``matched``, ``direct``, canonical_key = IBGE (the previous one turns ``superseded``); a rejected
text never becomes a claim and leaves the live description as it was. Nothing is deleted.

Paid, manual only (scripts/destino_copy.py): no beat, no scheduled task.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

import structlog
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from brave.core.models import (
    EditorialClaim,
    EditorialDocument,
    EditorialDocumentVersion,
    Municipio,
)
from brave.domains.editorial.mtur_seed import SOURCE as MTUR_SOURCE
from brave.domains.editorial.mtur_seed import URL_PREFIX as MTUR_PREFIX
from brave.domains.editorial.mtur_seed import _get, clean
from brave.domains.editorial.schema import is_copied, states_access, states_operational
from brave.shared.exceptions import CostGuardError, ProviderBalanceError
from brave.shared.grounding import (
    MIN_GROUNDEDNESS,
    groundedness_ratio,
    menciona_municipio,
    strip_dashes,
)

logger = structlog.get_logger(__name__)

SOURCE = "copy_destino"
LANE = "editorial_copy_destino"
URL_PREFIX = "copy://destino/"
SEED_PREFIX = f"{MTUR_PREFIX}destinos_seed/"
RAW_PREFIX = f"{MTUR_PREFIX}relatorio_raw/"
MAX_ATTRACTIONS_CHARS = 1500

SYSTEM = """Você é um copywriter especialista em turismo e conhecedor do Brasil, escrevendo para a Norteia, uma bússola confiável que orienta jornadas pelo Brasil real, com presença e propósito. Voz: inspiradora, humana, curiosa, prática e acolhedora, para um público inclusivo (famílias, casais, viajantes solo), nunca um único segmento.

OBJETIVO: escrever a descrição de um destino turístico (um município brasileiro), em português do Brasil, que desperte no leitor a vontade de conhecer o lugar e o faça querer incluí-lo no roteiro.

ESTRUTURA:
- Abra com um gancho que coloque o leitor no lugar e mostre por que vale a visita.
- Mostre o que torna o destino especial: paisagem, história, cultura, os atrativos que as fontes citam, sempre a partir dos fatos disponíveis.
- Feche com um convite à experiência (o que observar, o que sentir), não com logística.

LEITURA FLUIDA (texto fácil para qualquer leitor, como pede a WCAG 2.2):
- Frases curtas, de no máximo 20 palavras, com uma ideia por frase. Ordem direta e voz ativa.
- Palavras do dia a dia. Nomes próprios e medidas exatamente como nas fontes.
- De 120 a 180 palavras quando as fontes permitirem, em 2 ou 3 parágrafos curtos.

REGRA DE OURO (obrigatória, acima de qualquer objetivo de venda):
- NUNCA invente informações. Cada afirmação precisa estar no contexto desta mensagem (dados do Ministério do Turismo e fontes da web fornecidas).
- O texto do Ministério do Turismo foi escrito pelo próprio município: use os fatos dele, nunca as palavras dele. Reescreva tudo com a voz da Norteia, sem copiar frases.
- Não invente história, datas, números, prêmios, recordes, comodidades ou experiências que as fontes não trazem. Qualidades também são fatos: só use se o contexto disser.
- Se as fontes divergem, omita o ponto. Se não houver informação suficiente, escreva um texto mais curto e sensorial, sem afirmações factuais específicas.

PROIBIÇÕES:
- NÃO inclua dados operacionais: preço, horário, dias de funcionamento, contato (telefone, site, e-mail, redes), nem instruções de acesso (estradas, distâncias, meios de transporte, aeroporto).
- NUNCA use travessão (os caracteres "—" ou "–"). Prefira vírgulas, pontos ou parênteses.
- Evite clichês ("joia escondida", "imperdível", "paraíso", "único no mundo") e superlativos vagos.
- Sem títulos, sem emojis, sem listas, sem markdown. Prosa corrida.

Retorne APENAS a descrição final, sem comentários, sem preâmbulo."""


# -- the context ----------------------------------------------------------------------------

MTUR_TEXT = "Descrição do Mtur (autodeclarada pelo município)"


def _body(doc: EditorialDocument | None) -> dict[str, str]:
    """The stored row of a live Mtur document (its current version mirrors into body_text)."""
    if doc is None:
        return {}
    try:
        row = json.loads(doc.body_text or "{}")
    except ValueError:
        return {}
    return {str(k): str(v) for k, v in row.items()} if isinstance(row, dict) else {}


def _items(text: str | None) -> list[str]:
    """A list cell ("- A\\n- B", "A;\\nB", a JSON list) as its items."""
    if not text:
        return []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return [str(p).strip() for p in parsed if str(p).strip()]
    except ValueError:
        pass
    items = (re.sub(r"^[\s•*\-–]+", "", p).strip() for p in re.split(r"[;\n]", text))
    return [i for i in items if clean(i)]


def destino_context(seed_row: Mapping[str, str], raw_row: Mapping[str, str]) -> dict[str, str]:
    """``{label: text}`` the writer gets about the destination; empty and junk cells left out.

    Access facts are context (they help the writer understand the place) even though the prose
    must not state them."""
    attractions = "; ".join(_items(_get(raw_row, "Principais atrativos turísticos")))
    if len(attractions) > MAX_ATTRACTIONS_CHARS:
        attractions = attractions[:MAX_ATTRACTIONS_CHARS].rsplit(";", 1)[0]
    pairs = [
        (MTUR_TEXT, _get(seed_row, "descricao")),
        ("Segmentos turísticos", ", ".join(_items(_get(seed_row, "tags_destino")))),
        ("Região turística", _get(seed_row, "regiao_turistica")),
        ("Aeroporto no município", _get(raw_row, "Aeroporto")),
        ("Formas de acesso", ", ".join(_items(_get(raw_row, "Principal forma de acesso")))),
        ("Sinalização turística", _get(raw_row, "Situação atual da Sinalização")),
        ("Centro de Atendimento ao Turista", _get(raw_row, "Centro de Atendimento ao Turista")),
        ("Guias de turismo", _get(raw_row, "Possui guias")),
        ("Principais atrativos (lista do Mtur)", attractions),
    ]
    return {label: text for label, text in pairs if text}


@dataclass(frozen=True)
class Target:
    ibge: str
    uf: str
    nome: str
    context: dict[str, str]


def destino_target(session: Session, ibge: str) -> Target:
    """The destination of ``ibge`` with its context from the live Mtur documents."""
    seed = _body(session.get(EditorialDocument, f"{SEED_PREFIX}{ibge}"))
    raw = _body(session.get(EditorialDocument, f"{RAW_PREFIX}{ibge}"))
    muni = session.get(Municipio, ibge)
    nome = muni.nome if muni else (_get(seed, "municipio_destino") or ibge)
    uf = muni.uf if muni else (_get(seed, "estado_uf") or "").upper()
    return Target(ibge, uf, nome, destino_context(seed, raw))


def pending_destinos(session: Session, uf: str, *, limit: int | None = None) -> list[Target]:
    """Destinations of ``uf`` with a LIVE Mtur seed row (a retired one has only superseded
    claims) whose description is not up to date, by IBGE code:

      - up to date: the live ``copy_destino`` claim was created after the seed row last changed
        (a rejected attempt is a new version, never that claim: it hides no seed change);
      - rejected for this seed version (the last attempt failed a gate after the seed row last
        changed): waits for the next seed change instead of paying the search again.
    """
    uf = uf.upper()
    live_seed = (
        select(EditorialClaim.id)
        .where(
            EditorialClaim.document_url == EditorialDocument.url,
            EditorialClaim.superseded_at.is_(None),
        )
        .exists()
    )
    seeds = session.scalars(
        select(EditorialDocument)
        .where(
            EditorialDocument.source == MTUR_SOURCE,
            EditorialDocument.uf == uf,
            EditorialDocument.url.like(f"{SEED_PREFIX}%"),
            live_seed,
        )
        .order_by(EditorialDocument.url)
    ).all()
    copies = {
        d.url: d
        for d in session.scalars(
            select(EditorialDocument).where(
                EditorialDocument.source == SOURCE, EditorialDocument.uf == uf
            )
        )
    }
    described: dict[str, datetime] = {
        url: made
        for url, made in session.execute(
            select(EditorialClaim.document_url, EditorialClaim.created_at).where(
                EditorialClaim.source == SOURCE, EditorialClaim.superseded_at.is_(None)
            )
        )
    }
    out: list[Target] = []
    for seed in seeds:
        ibge = seed.url.rsplit("/", 1)[1]
        url = f"{URL_PREFIX}{ibge}"
        made = described.get(url)
        if made is not None and made >= seed.fetched_at:
            continue  # the live description is newer than the seed row
        copy = copies.get(url)
        if copy is not None and copy.error is not None and copy.fetched_at >= seed.fetched_at:
            continue  # rejected for this seed version: not paid again until it changes
        out.append(destino_target(session, ibge))
        if limit is not None and len(out) >= limit:
            break
    return out


# -- the request and the gates --------------------------------------------------------------


def search_request(nome: str, uf: str) -> tuple[list[str], str]:
    """``(queries, objective)`` of the one Parallel search of a destination."""
    queries = [f"{nome} {uf} turismo história cultura natureza", f'"{nome}" {uf} destino turístico']
    objective = (
        f"Fatos verificáveis sobre o destino turístico {nome}/{uf}, Brasil: história, cultura, "
        "natureza, atrativos, o que ver e fazer."
    )
    return queries, objective


def build_prompt(target: Target, fontes: str) -> str:
    lines = [f"Destino: {target.nome}/{target.uf}.", ""]
    if target.context:
        lines.append("DADOS DO MINISTÉRIO DO TURISMO (questionário respondido pelo município):")
        lines += [f"- {label}: {text}" for label, text in target.context.items()]
        lines.append("")
    if fontes:
        lines += ["FONTES ENCONTRADAS NA WEB (use apenas estas):", fontes, ""]
    lines.append(
        "Escreva a descrição editorial da Norteia para este destino, baseada apenas nos dados "
        "acima. Se eles não bastarem, escreva uma descrição sensorial mais curta, sem afirmações "
        "factuais específicas."
    )
    return "\n".join(lines)


@dataclass(frozen=True)
class Written:
    text: str  # the prose (or the rejected draft, kept for review)
    verdict: str  # "ok" | sem_contexto | vazio | dado_operacional | copied | nao_fundamentada
    prompt: str = ""
    groundedness: float | None = None
    search: dict[str, Any] | None = None


async def write(llm: Any, search: Any, target: Target, *, model: str) -> Written:
    """Search → input gate → write (no tool) → output gates. CostGuardError and
    ProviderBalanceError propagate; any other failure propagates too (the caller counts it)."""
    queries, objective = search_request(target.nome, target.uf)
    busca = await search.search(queries, objective)
    record = {
        "search_id": busca.search_id, "queries": busca.queries, "objective": busca.objective,
        "results": busca.results, "usd": busca.usd,
    }  # fmt: skip
    fontes = busca.fontes()
    if not menciona_municipio(fontes, target.nome):
        fontes = ""  # a search that never names the town is about somewhere else
    if not fontes and MTUR_TEXT not in target.context:
        return Written("", "sem_contexto", search=record)
    prompt = build_prompt(target, fontes)
    raw = await llm.generate(
        [{"role": "user", "content": prompt}], model, system=SYSTEM, tools=None
    )
    text = strip_dashes(raw or "")
    if not text:
        return Written("", "vazio", prompt, search=record)
    if states_operational(text) or states_access(text):
        return Written(text, "dado_operacional", prompt, search=record)
    mtur_text = target.context.get(MTUR_TEXT, "")
    if mtur_text and is_copied(text, mtur_text):
        return Written(text, "copied", prompt, search=record)  # the Mtur's words, not a rewrite
    ratio = groundedness_ratio(text, prompt)
    if ratio < MIN_GROUNDEDNESS:
        return Written(text, "nao_fundamentada", prompt, ratio, record)
    return Written(text, "ok", prompt, ratio, record)


# -- storage and the run --------------------------------------------------------------------


def _evidence(written: Written) -> str:
    urls = [str(r.get("url")) for r in (written.search or {}).get("results") or [] if r.get("url")]
    return f"groundedness={written.groundedness:.2f} " + " ".join(urls[:3])


def _store(session: Session, t: Target, written: Written, *, model: str, today: date) -> None:
    """A new version (the whole run) and, when the text passed, the description claim (the
    previous one superseded). A rejected text leaves the live claim alone."""
    url = f"{URL_PREFIX}{t.ibge}"
    record = {
        "model": model, "verdict": written.verdict, "text": written.text,
        "groundedness": written.groundedness, "prompt": written.prompt,
        "search": written.search, "context": t.context,
    }  # fmt: skip
    blob = json.dumps(record, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(blob.encode()).hexdigest()
    now = datetime.now(UTC)
    doc = session.get(EditorialDocument, url)
    if doc is None:
        doc = EditorialDocument(
            url=url, source=SOURCE, uf=t.uf, published_time=today, content_hash=digest,
            body_text=written.text, kml_points=[], fetched_at=now, extracted_at=now,
        )  # fmt: skip
        session.add(doc)
        session.flush()
    version = EditorialDocumentVersion(
        id=uuid.uuid4(), document_url=url, content_hash=digest, html=blob, kml_raw={},
        body_text=written.text, published_time=today, fetched_at=now,
    )  # fmt: skip
    session.add(version)
    session.flush()
    doc.content_hash, doc.body_text, doc.published_time, doc.uf = digest, written.text, today, t.uf
    doc.fetched_at, doc.extracted_at, doc.current_version_id = now, now, version.id
    doc.error = None if written.verdict == "ok" else written.verdict
    if written.verdict != "ok":
        return
    session.execute(
        update(EditorialClaim)
        .where(EditorialClaim.document_url == url, EditorialClaim.status != "superseded")
        .values(
            superseded_from_status=EditorialClaim.status, status="superseded", superseded_at=now
        )
    )
    session.add(
        EditorialClaim(
            id=uuid.uuid4(),
            document_url=url,
            version_id=version.id,
            source=SOURCE,
            entity_kind="destino",
            entity_name=t.nome,
            municipio_text=t.nome,
            canonical_key=t.ibge,
            match_method="direct",
            field="description",
            value=written.text,
            stability="estavel",
            evidence=_evidence(written),
            published_time=today,
            status="matched",
            created_at=now,  # pending_destinos' up-to-date marker: the real instant
        )  # fmt: skip
    )


@dataclass
class FillResult:
    destinos: int = 0  # searched and stored (one paid search each)
    written: int = 0  # descriptions that passed the gates (claims)
    rejected: Counter[str] = field(default_factory=Counter)  # verdict -> destinations
    failed: int = 0  # search or model failed: nothing stored, picked again next run


async def fill(
    session: Session,
    llm: Any,
    search: Any,
    *,
    model: str,
    targets: list[Target],
    today: date | None = None,
) -> FillResult:
    """Write + store each target, committed one by one (a paid call is never lost to a later
    failure). The budget wall and a provider balance wall stop the run and propagate."""
    today = today or date.today()
    result = FillResult()
    for t in targets:
        try:
            written = await write(llm, search, t, model=model)
        except (CostGuardError, ProviderBalanceError):
            session.commit()  # the cost rows of the calls already paid for
            raise
        except Exception as exc:  # noqa: BLE001 — one destination must not stop the others
            session.commit()
            result.failed += 1
            logger.warning("destino_copy_failed", ibge=t.ibge, error=str(exc)[:300])
            continue
        _store(session, t, written, model=model, today=today)
        session.commit()
        result.destinos += 1
        if written.verdict == "ok":
            result.written += 1
        else:
            result.rejected[written.verdict] += 1
            logger.info("destino_copy_rejected", ibge=t.ibge, verdict=written.verdict)
    logger.info(
        "destino_copy_filled", destinos=result.destinos, written=result.written,
        rejected=dict(result.rejected), failed=result.failed,
    )  # fmt: skip
    return result
