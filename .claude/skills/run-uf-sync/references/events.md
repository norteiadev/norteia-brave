# Monitor events → action

## Sweep monitor failures

`scripts/monitors/sweep.sh` prints `FALHA <what>`. The run goes on while you fix. Follow **Failures and code fixes** in `SKILL.md` (capture → analyze → fix → review → correction → PR → merge → update `main` → restart only what needs it). A fix to the sweep path is loaded with a short pause, a worker restart and an immediate resume of the same UF; any other fix needs no pause.

| `FALHA …` | Action |
|---|---|
| `motor pausado: {reason: …}` | The engine paused itself: `daily_budget` / `provider_balance` rows below. A pause the user asked for needs nothing. |
| `sessão TA ausente` | Session dead: **TA session** below (reinject the saved cURL with `scripts/ta_bootstrap.py` first; ask for a new one only if the canary fails). |
| `internet caiu (desde …)` (a notice, not a `FALHA`) | Nothing to do: every TA request waits (polling every 15 s, the session TTL kept alive) and resends once the internet is back, on the same card. The monitor prints `internet voltou` when it does. Hours offline only cycle the producer through its time-budget hand-overs at the same page. |
| `páginas TA bloqueadas (403)` (a notice) | DataDome 403s the attraction pages while the listing answers: the sweep goes on, placing cards by name without `ta_backfilled_at`, and retries one page every 5 min (`páginas TA voltaram` when one answers). Ask the user for a fresh paginação cURL now (a CAPTCHA pending in their browser first); after the sweep, the **Backfill gap check** (step 4) redoes those pages. A 403 on the listing itself still stops the sweep (`sessão TA ausente`). |
| `produtor falhou` | Blocking. Get the traceback (`docker compose logs --since 10m worker`), fix through **Failures and code fixes**, restart the worker and resume the same UF. |
| `serviço parado: …` | `docker compose up -d <svc>`. A restart you planned is benign. |
| `norteia-api fora` | Benign for < 1 min (a DEV deploy). Longer: tell the user. Pushes wait for repush. |
| `quarentena +N (última: …ibge_unmatched…)` | Agency or shop names and cards TA places in the wrong UF: expected, a handful per UF. Dozens point to the resolver: fix it while the run goes on, bumping `IBGE_RESOLVER_VERSION` so a re-sweep retries them, then pause, restart the worker and resume. |
| `logs: N linha(s) de erro; 1ª: …` | Read the first line. Match it in the tables below. A traceback that repeats on every card: fix it now, then pause, restart the worker and resume (sweep path in **Failures and code fixes**). |
| `api: engine/status inacessível` | API container down or bearer wrong: `docker compose ps`, `scripts/monitors/stack.sh`. |
| `postgres: runs_history ilegível` | Postgres (or `docker compose exec`) unreachable. The monitor keeps watching instead of ending: `docker compose ps postgres`. |

## 429 monitor

`429 <host> ×N` lines from `scripts/monitors/throttle.sh`. The clients retry on their own. A scattered line is **benign**: say so in one line. **Persistent** means the same host in 3 lines in a row (3 min).

| Host | Persistent → action |
|---|---|
| `query.wikidata.org` | The WDQS budget is 60 s of query time per minute per UA+IP, and the lane runs at its edge even serially. The client still ignores `Retry-After`. Pause with `POST /api/v1/engine/mode {"mode":"PAUSADO"}`, wait 5 min, resume the same UF. Tell the user that the `Retry-After` fix is due. |
| `commons.wikimedia.org`, `upload.wikimedia.org` | Raise `BRAVE_IMAGES_MIN_INTERVAL_S`, for example to 2.0. Restart the worker, then resume the same UF. |
| `www.tripadvisor.com.br` | The sweep re-enqueues itself after `Retry-After`. Act only when the sweep monitor shows no new pages: see **TA session** below. |
| `places.googleapis.com` | Places quota. Check the cost monitor and the Google Cloud quota page. Tell the user. |
| `openrouter.ai`, `generativelanguage.googleapis.com`, `api.anthropic.com` | LLM rate limit in describe. Gemini caps input at 1M tokens/min. Lower the describe batch, or wait and resume. |

The tables below match lines from the seven stage monitors, used to dig into a `FALHA`.

Read the line, find its row, act. Rows marked **benign** need no action; say so to the user in one line and keep watching.

## Benign (expected noise)

| Event | Why it is benign |
|---|---|
| `ta_paginated_gql_page ... page=1 offset=0` on a different `ForkPoolWorker` every 10 min | The `ta-keepalive` beat pinging MG to slide the TA session TTL. The sweep's own pages carry increasing `offset`. |
| `engine_uf_dispatched depth=nascente_rio_mar ... source=default` during a describe run | Internal labels of the describe action. `runs_history` records it as `descricao`. |
| `engine/status` keeps `source=tripadvisor depth=nascente_rio` during describe/backfill | Describe/backfill do not overwrite those Redis keys. |
| `[stack] api/worker/beat: NOT RUNNING` → `running` within ~30 s | A planned restart (`docker compose restart worker beat` or `up -d`). |
| `norteia-api: health=502` / `norteia_api_down` for < 1 min | A DEV deploy restarting the API container. Repush (every 15 min) recovers any skipped push. |
| funnel `rio` grows past the TA card count | Parent destinos `ibge:<UF>:<ibge>` are synthesized per município. They stay in DLQ (score 38) and reach the API inside the attraction push. |
| `places_enrich_hard_descarte reason=…` | Google marks the place closed or a business on a non-attraction card → `descarte` (`closed_place` / `nao_atrativo`). Correct verdict. |
| `places_enrich_dlq_review reason=…` | Google says closed/business but TA files it as a place to visit → DLQ for a steward (`google_tipo_negocio` / `google_fechado_revisao`). |
| DLQ reason `closed_temporarily`, `descricao_nao_fundamentada`, `municipio_nao_confirmado` | Liveness and description gates holding a record for steward review. |
| `describe_uf` keeps chaining after the expected chunk count | Records refused by a gate earlier are retried while `descricao_attempts < 3`. Cost ~US$0.002 each. |

## Act on these

| Event | Cause | Action |
|---|---|---|
| `sweep_tripadvisor_session_fail_fast`, engine → DESLIGADO | TA 403/captcha: session dead | Ask the user for a fresh paginação cURL (see **TA session** below; a CAPTCHA pending in their browser first), inject, restart the sweep. Already-ingested cards are skipped. |
| `PersistedQueryNotFound`, `ta_keepalive_error error_type=SourceSchemaError`, inject returns 503 `canary_unverified` | TA rotated the listing qid | Since 02/12/2026 DevTools shows no listing GraphQL call, so the new qid has to be found in the page's JS bundles (Sources › search `AttractionsFusion` / `preRegisteredQueryId`; not yet tried) and confirmed from the console with a POST to `/data/graphql/ids` (`status.success`, `totalResults`); set `BRAVE_TA_QUERY_ID_OVERRIDE={"listing":"<qid>"}` in `.env`; `docker compose up -d api worker beat`; inject the session. Then update `_LISTING_QID_GQL` in `brave/domains/tripadvisor/client.py` in a PR. |
| `sweep_tripadvisor_rate_limited` | TA 429 | Nothing: the task re-enqueues itself with `Retry-After` (max 5 without progress). Escalate only if it repeats with no new pages. |
| `PAUSE_REASON {reason: daily_budget}` | Cost guard of the UTC day | Tell the user. Either wait for the UTC day to turn (beat resumes) or the user raises the cap. |
| `PAUSE_REASON {reason: provider_balance}` / `task_provider_balance` | A provider's credit is exhausted (Places key `total_cap_usd`, or Apify `APIFY_TOTAL_USD_CAP`) | Stop. Places: the user swaps `BRAVE_PLACES_API_KEY`. Apify: when `.env` holds spare keys (`BRAVE_APIFY_API_KEY_<N>`), swap to the next one without asking: after `FIM … parcial`, `scripts/apify_swap.sh BRAVE_APIFY_API_KEY_<N>` (sets the key and `APIFY_TOTAL_USD_CAP` = global counter + its credit; refuses a key under US$0.50, which Apify 402s). Otherwise the user recharges or adds a key. Then `docker compose up -d api worker beat`, check the worker's key suffix, and resume. Key order and state: Engram `brave/apify/rotacao-chaves`. |
| `places ... credit at 80%+` (cost monitor) | Places key near its credit | Warn the user before starting another UF. Hybrid lane: ~US$0.007 Places + ~US$0.007 Apify per atrativo; check the Apify credit too (`/api/v1/cost` `.apify`). |
| `publish_rejected status=4xx` / funnel `REJECTED>0` / `last push_error` | norteia-api refused the payload (contract) | Read `push_error`; it is a contract bug, not transient. Report it; repush happens only after 24 h or via `POST /api/v1/mar/repush`. |
| api-ingest `ingest_probe=401` | `brave-ingest` Sanctum token expired (30-day TTL) | Renew (see **Token** below). |
| `laravel: ... ERROR` | norteia-api raised during ingest | Read it. A 1062 duplicate on `destinations` should no longer happen (api#105); anything else is an API bug to report. |
| funnel `poison_quarantine` rising | A card failed parsing/validation | `scripts/api.sh GET /api/v1/failures`. Does not block the run. |
| `[stack] docker VM: ... LOW` / `CRITICAL` or swap growing | Docker VM memory pressure | Tell the user: stop other ddev projects, or raise Docker Desktop memory (restarts every container, other projects included, so it is the user's call). |
| `[stack] ... restarts=N` growing | Crash loop / OOM | `docker compose logs --tail 100 <svc>`. |
| summary `sem_backfill > 0` after a sweep | TA part of some cards incomplete; describe skips them | `scripts/api.sh POST /api/v1/tripadvisor/backfill`, wait for `ta_backfill_batch outcome=done`, re-run describe. |
| `Traceback`, `WorkerLostError`, `TimeLimitExceeded` | Worker failure | Read the surrounding log; the sweep re-enqueues on its own time budget (~55 min). Report anything else. |

## TA session

Only the user can capture it. Pre-flight requires **two** cURLs, both gitignored in `scripts/single_attraction/`. Capture them in Chrome, logged in on TripAdvisor. **Solve any CAPTCHA TripAdvisor shows first**: a cookie captured while one is pending dies within minutes (see below).

Since 02/12/2026 TripAdvisor's listing page (now Vue) paginates without any `POST /data/graphql/ids` in the browser, so there is no GraphQL call to copy. Capture the **page load** itself: the inject only uses its cookies (`datadome`, `TASID`) and User-Agent, and the sweep's listing qid is pinned in the client (`_LISTING_QID_GQL`). The endpoint still answers that qid (checked 02/12 from the page: SP unfiltered `totalResults` 10000, category 47 2142).

1. **Paginação → `ta_paginacao.curl`. This is the one to inject.**
   - Open the UF's attractions listing, e.g. `https://www.tripadvisor.com.br/Attractions-g303598-Activities-State_of_Sao_Paulo.html`.
   - DevTools › Network › filter **Doc**, reload, right-click the `Attractions-g…-Activities…` document › Copy › Copy as cURL (bash).
   - Pre-flight checks it has a `datadome` cookie and comes from an `Attractions-g…-Activities` page.
2. **Página Brazil → `ta_brazil.curl`. This is the fallback.** The same, on `https://www.tripadvisor.com.br/Attractions-g294280-Activities-Brazil.html`: Copy as cURL the document. It carries a fresh `datadome` too. Inject it when the paginação one fails the canary or probe.

To check or rotate the listing qid (`PersistedQueryNotFound`), DevTools no longer shows it: from the listing page's console, POST the sweep's payload to `/data/graphql/ids` with the qid and look at `status.success` / `totalResults`.

```bash
set -a; . ./.env; set +a
.venv/bin/python scripts/ta_bootstrap.py --curl scripts/single_attraction/ta_paginacao.curl --endpoint http://localhost:8000
```

When the cURL is in this Mac's clipboard, `scripts/ta_curl_paste.sh paginacao` saves it (0600, never printed) and runs this inject; `scripts/ta_curl_paste.sh brazil` only saves. Never capture it from an isolated or CDP-driven Chrome: DataDome flagged that profile on 03/11, and the user ruled it out.

Done when you see `Session injected — canary result: ready`, then a pre-flight `OK    TA probe` and no `FAIL  cURL` line. A successful inject also clears the keepalive failure streak and the `needs_bootstrap` marker.

**A 403 that comes back within minutes of a fresh cURL means the browser itself is flagged.** On 28/10, two fresh cURLs had their attraction pages 403'd after 16 and 8 min. Re-injecting did not help. TripAdvisor had a CAPTCHA pending in the user's Chrome. After it was solved, a new cURL held for the rest of MG. The keep-alive does not cure it: it renews the session through the listing, which DataDome still lets through, while the flagged `datadome` cookie keeps 403ing the attraction pages (SP, 04/11). Only a fresh browser cURL fixes it, with no CAPTCHA needed.

That same day an orphaned `ta_keepalive.py` from an old session had been pinging TA from the host every 5 min for 11 days: same IP, its own cookies. Pre-flight now WARNs on any such process. Kill it before a sweep.

The canary checks the listing and one attraction page (`probe_page`). A 422 `invalid_session` with the listing fine therefore means DataDome is blocking the pages: check for a pending CAPTCHA, or inject the fallback cURL. Pre-flight's `TA probe` re-checks the live session right before the sweep.

## Token

```bash
ssh norteia-dev 'docker exec dev-norteia-api php artisan tinker --execute="echo \App\Models\User::find(1)->createToken(\"brave-ingest\", [\"territorial:ingest\"])->plainTextToken;"'
```

Write it QUOTED into `.env` as `BRAVE_NORTEIA_API_SERVICE_TOKEN="<id|secret>"` without printing it, then `docker compose up -d api worker beat`.
