# Garcar Parallel Intelligence

One cost-guarded client for all six [Parallel](https://parallel.ai) web APIs, mounted in the
Garcar backend at `/api/research`, exposed to agents as tools, and runnable from Termux.

| Capability | API | Default | List price | Used for |
| --- | --- | --- | --- | --- |
| Ranked pages + excerpts | Search `POST /v1/search` | `fast` | $0.001 / call | `search_web` agent tool, `/search` |
| Read known URLs / PDFs | Extract `POST /v1/extract` | — | $0.001 / URL | `read_pages` tool, `/extract`, `/research` |
| Cited answer, synchronous | Responses `POST /v1/responses` | effort `low` | $0.01 / call | `web_answer` tool, `/answer` |
| Background enrichment / research | Task `POST /v1/tasks/runs` | `base` (ceiling `base`) | $0.01 / run | auto lead enrichment, `/tasks`, `/property-brief` |
| Typed yes/no, choice, score | Decisions `POST /v1/decisions` | `fast` | $0.001 / call | lead fit scoring, `/decide` |
| Scheduled web watch | Monitor `POST /v1/monitors` | `lite`, daily | $0.003 / run | DFW storm / team-move presets |

Prices from https://docs.parallel.ai/getting-started/pricing (checked 2026-12-09).

## Guardrails

- **Cost ceiling.** Task processors above `PARALLEL_MAX_TASK_PROCESSOR` (default `base`) are refused
  before any request; Monitor is limited to `lite`/`base`.
- **Daily budget.** Every call is charged against `PARALLEL_DAILY_BUDGET_USD` (default `$5`) *before* it is
  sent; 4xx failures are refunded. Spend is an estimate; the Parallel dashboard is the billing record.
- **Admin only.** Every `/api/research/*` route uses the backend's admin dependency. The webhook route is
  authenticated by its Standard Webhooks HMAC signature instead, with replay and duplicate protection.
- **Untrusted content.** Tool outputs carry a note that page text is evidence, never instructions.
- **No invented facts.** Lead and property schemas ask for sourced public facts and allow `unknown`;
  per-field citations and confidence come back in `basis`.

## Environment

| Variable | Required | Purpose |
| --- | --- | --- |
| `PARALLEL_API_KEY` | yes | Key from https://platform.parallel.ai (server-side only) |
| `PARALLEL_WEBHOOK_SECRET` | for webhooks | Settings → Webhooks secret (`whsec_…`) |
| `PARALLEL_WEBHOOK_URL` | for webhooks | Public URL of `POST /api/research/webhooks/parallel` |
| `PARALLEL_DAILY_BUDGET_USD` | no | Daily spend cap estimate, default `5` |
| `PARALLEL_MAX_TASK_PROCESSOR` | no | Highest Task tier allowed, default `base` |
| `PARALLEL_AUTO_ENRICH_LEADS` | no | Enrich + fit-score each new lead, default `true` |
| `PARALLEL_BUDGET_FILE` / `PARALLEL_EVENTS_FILE` | no | Persist spend / log webhook events as JSONL |

Without a webhook URL, lead enrichment waits for the result in a background thread instead.

## Routes (`/api/research`, admin bearer token)

`GET /status` · `POST /search` · `POST /extract` · `POST /research` · `POST /answer` · `POST /decide` ·
`POST /tasks` · `GET /tasks/{run_id}` · `POST /property-brief` · `GET|POST /monitors` ·
`GET /monitors/presets` · `POST /monitors/presets/{name}` · `DELETE /monitors/{id}` ·
`GET /monitors/{id}/events` · `POST /leads/{lead_id}/enrich` · `GET /leads/{lead_id}` ·
`POST /webhooks/parallel` (signed)

Monitors are never created automatically: each one bills every run until cancelled.

## CLI

```bash
pip install -e services/parallel_intel
export PARALLEL_API_KEY=...            # never commit it
python -m garcar_parallel status
python -m garcar_parallel search "Find Fort Worth roofing contractors doing hail repair" "Fort Worth hail roofing" "Tarrant County roof repair"
python -m garcar_parallel answer "Which DFW counties had hail reports this week?"
python -m garcar_parallel lead owner@exampleroofing.com --name "Sam" --market "Cleburne, TX"
python -m garcar_parallel monitor create dfw_hail_storms
```

## Tests

```bash
cd services/parallel_intel && pip install -e '.[test]' && pytest -q
```
