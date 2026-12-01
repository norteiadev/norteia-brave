# Dados Seed → Brave → norteia-api (fonte `mtur`)

Status: plano (27/11/2026); G1 aprovado em 01/12. F1 implementada no worktree (importador, schema, resolver); `--apply` e repush só com autorização.

## Decisões do usuário (27/11)

1. As planilhas entram com fonte **`mtur`**. Isso vale para os arquivos do Mtur (seed, RAW, Atividades) e também para Victor e Explorador.
2. NotebookLM **não** entra.
3. A norteia-api ganha endpoints e colunas. O objetivo é ter o máximo de dados sobre cada destino e atrativo na API.

## O que a análise mostrou

- **Destino.**
  - A API **já aceita** estes campos de destino, que o Brave não manda: `description`, `offer_type`, `latitude`/`longitude`, `seasonality`, `best_time_to_visit`, `how_to_get_there`, `connectivity_level`, `estimated_hotel_capacity` e `predominant_audience_profile`.
  - Hoje o push de destino leva só `tourist_name`, `municipio_ibge`, `reliability_score`, `provenance` e `participates_mtur`.
  - **É o maior ganho com o menor diff, e só do lado Brave.**
- **API, tabelas que existem mas não são alimentadas:** `tourist_regions` (type `official_mtur`), `tourism_segments` (pivots em destino e atrativo), `destination_aliases`, `seasonal_events`, `flow_level`/`structure_level`, e `attractions.price`/`free_entry`.
- **API, campos que não existem:** aeroporto, CAT, guias, leitos, telefonia/internet separadas, sinalização, patrimônio, náutica/pesca/mergulho, apelidos de atrativo, melhor horário de atrativo.
- **Resolver editorial:** escolhe a claim mais recente (`published_time`) e não olha a fonte. Pela regra atual, `web_parallel` (nov/26) venceria `mtur` (2025 / abr/26).

## Fontes e o que cada uma alimenta

| Arquivo | Entidade | Campos |
|---|---|---|
| `Destinos_mtur_seed.xlsx` (3.049) | destino | description, segmentos (tags), região, categoria → offer_type, coordenadas (via `geom`) |
| `Relatorio_mtur_04_12_25_RAW.xlsx` (2.954) | destino | aeroporto + forma de acesso + transporte → how_to_get_there; telefonia + internet → connectivity_level; CAT; guias; nº de hospedagens; sinalização; lista de atrativos (seed de discovery) |
| `Atividades Turísticas` (27 UFs, 2.765) | destino | período de maior fluxo → seasonality; leitos → estimated_hotel_capacity; patrimônio natural/cultural; pesca/mergulho/vela/náutica |
| `Victor/*.xlsx` (198) | atrativo | how_to_get_there, local_infrastructure, tips (melhorHorario + guias), price/free_entry, opening_hours, aliases, descrição (contexto para o copywriter, não substitui `descricao_editorial`) |
| `Explorador_Atracoes_upload.xlsx` (207) | atrativo | opening_hours, price, local_infrastructure, como reservar → tips |

Correções na carga:
- Coordenadas sem o ponto decimal: usar o `geom` (seed) ou o Places (Victor). Não inferir a escala.
- Explorador: resolver o IBGE por município + UF, não pelo código da planilha. Linhas com vários municípios ficam de fora.
- Itens do RAW que têm cara de evento vão para `seasonal_events`, não para atrativo.

## Fases

### F1. Brave: carga `mtur` + push de destino com o que a API já aceita (sem mudança na API)

1. Criar `scripts/mtur_seed_import.py` (`--dry-run` como padrão, `--apply`). O script lê os xlsx de um diretório passado como argumento e guarda cada linha como `editorial_documents` (source `mtur`, url `mtur://<arquivo>/<ibge>[/<atrativo>]`). A linha inteira vai em `editorial_document_versions`, para manter a proveniência; nada é apagado.
2. Gerar as claims de forma determinística, sem LLM:
   - Atrativo: casar com o Mar pela mesma regra de nome/IBGE do resolver. O match vira claim `direct` e o que não casa fica `unmatched`.
   - Destino: claims `DestinoFields`.
   - Os textos compostos (how_to_get_there, connectivity_level) saem de um template fixo, sem invenção.
3. Ampliar `DestinoFields` com `description` e `estimated_hotel_capacity`. `offer_type` e lat/lng saem de `municipios` (já seedado) no `build_push_payload`.
4. Fazer o push de destino mandar todos os campos de destino que a API aceita.
5. Precedência da fonte no resolver. Proposta: para destino, `mtur` > `web_parallel` (fonte oficial); para atrativo, vale o mais recente. **Decisão sua.**
6. Adicionar `mtur` em `editorial_sources`.
7. Testes offline: importador (fixtures xlsx pequenas), resolver (precedência) e payload de destino.

Tempo de agente: ~2–3 h. Depois do merge: `--apply` local, repush dos destinos (só com sua autorização).

### F2. norteia-api: contrato novo (tarefa cruzada, `.hurl` primeiro)

**No ingest de destino, ligar o que já existe:**
- `tourist_region {name, type: official_mtur}`, `segments[]` (upsert em `tourism_segments` + pivot), `aliases[]` e `events[]` (`seasonal_events`).
- Colunas novas: `has_airport` bool + `airport_info`, `main_access` (rodovia/aérea/fluvial…), `access_condition`, `signage_condition`, `mobile_quality`, `internet_quality`, `has_tourist_center` + `tourist_center_name`, `has_guides`, `lodging_count`, `beds_count`, `peak_months` json.
- Coluna `mtur_profile` json para o resto do questionário (patrimônio, náutica, pesca, mergulho). Assim a API não precisa de 20 colunas que ninguém filtra.

**No ingest de atrativo:**
- Ligar `price`, `free_entry` e `segments[]`.
- Colunas novas: `aliases` json, `best_time_of_day`, `guides_info`.
- Os campos voláteis (`price`, `free_entry`, `opening_hours`) vão com `*_checked_at` para o front mostrar a data.

**Brave:** mandar os blocos novos, e `VOLATILE_FIELDS` passa a ser enviado com data, em vez de ficar retido.

Tempo de agente: ~3–4 h na API + ~1–2 h no Brave. Dependem de gente: revisão e merge dos dois PRs, migração em DEV.

### F3. Atrativos novos (Places, pago: G2)

- Os ~150 do Victor e do Explorador que não estão no Mar, mais os ~3.800 nomes do RAW (sem eventos) em municípios com Mar, viram seeds de busca no Places. O Places traz `place_id`, coordenada e status, e o score normal decide se o atrativo vai para o Mar ou para a DLQ. Depois do match, os campos do Victor e do Explorador entram como claims `mtur` (F1).
- Os ~5.900 nomes em municípios sem nenhum Mar ficam para depois, porque precisam de destino-pai e sweep da UF.
- O lane Places default está dormente (`source.default.enabled=false`), então é preciso um modo "seed por nome" que não religue o discovery inteiro.
- Custo: ~4.000 Text Search. Estimar antes de rodar, e só rodar com o seu ok.

Tempo de agente: ~2–3 h + execução.

## Fora de escopo

- NotebookLM.
- Os campos de gestão pública das Atividades (leis, ISS, fundos, planos).
- Hospedagem e gastronomia (Maragogi): são negócios, outro domínio.

## Decisões do G1 (01/12)

1. Precedência: no destino, `mtur` vence `web_parallel`; no atrativo, vale a claim mais recente.
2. Victor e Explorador entram como `mtur`. O Victor é da Norteia: é pesquisa interna, não de terceiros.
3. Ordem F1 → F2 → F3, conduzida pela skill `work-task`.

## Decisões do usuário (01/12, F1b)

1. O questionário do Mtur não gera mais `how_to_get_there` de destino: 82% respondem só "Rodovia", e a resposta é autodeclarada. As respostas ficam na linha guardada, como contexto.
2. A descrição de destino que vai para a API sai do copywriter de destino (fonte `copy_destino`, `scripts/destino_copy.py`), na voz da Norteia. O texto do Mtur vira `mtur_description`: fica no Brave, é contexto do copywriter e **nunca** vai para a API.
3. `connectivity_level` do Mtur continua como está.
4. No destino a precedência é `copy_destino` > `mtur` > o resto.
5. O writer do cascade (atrativo e destino) é o Gemini 3.5 Flash-Lite.
6. O `scripts/destino_copy.py --apply` é pago: só roda com o ok do usuário (G2). Não há beat nem task agendada.

## Incidente (01/12) e o passo de resolve explícito

- **O que houve:** o `resolve_uf` faz `session.commit()` interno. Um teste "com rollback" rodou o resolve e gravou o outbox de destinos (`editorial_destinations`), e o beat `editorial-push-destinations` mandou 74 destinos do ES para a DEV. A DEV foi revertida e o push ficou pausado (`editorial_push_enabled=false`).
- **Correção no Brave:**
  1. O `scripts/destino_copy.py --apply` não resolve mais nada: grava só documentos, versões e claims de `copy_destino` e indica o próximo passo.
  2. A resolução virou um passo explícito: `scripts/editorial_resolve.py --uf UF` faz o dry-run de verdade (`resolve_uf(commit=False)` + rollback) e imprime o diff do outbox; `--apply` grava. O `python -m brave.cli editorial-resolve UF` (Celery) continua gravando direto, sem dry-run.
  3. `resolve_uf(commit=False)` existe para isso; o padrão continua `True`.
  4. Uma coluna que sai de um destino já enviado vira tombstone e vai em `editorial_cleared` no push (ex.: o `how_to_get_there` do Mtur antigo, depois do reimport). A norteia-api ainda não aceita `editorial_cleared` no destino: a chave é descartada sem erro até a F2 (norteia-api#306).
- **Ordem segura:** `mtur_seed_import --apply` → `destino_copy --apply` → `editorial_resolve` (dry-run, conferir o diff) → `editorial_resolve --apply` → só então religar `editorial_push_enabled`.

### Religar o push depois do merge (review de 01/12)

- Os beats resolvem todas as fontes de `editorial_sources`, `copy_destino` e `mtur` inclusive. Isso é o desenho: o controle do envio é o `editorial_push_enabled`, hoje pausado. Tirar as fontes dos beats faria os beats limparem os valores.
- **A primeira religação do `editorial_push_enabled` depois do merge exige antes um `scripts/editorial_resolve.py --uf UF` em dry-run para cada UF afetada, revisado com o usuário.**
- O `editorial_cleared` do destino fica atrás de `editorial_destination_cleared_enabled` (padrão desligado) até a norteia-api#306. Desligado, as tombstones não entram no payload nem no digest. Ligado, o payload muda e as linhas já enviadas com tombstone são reenviadas uma vez.
