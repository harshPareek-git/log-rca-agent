# Log RCA Agent

A FastAPI service that does root cause analysis (RCA) on application logs. You give it a
time window; it reads the log lines in that window, asks an LLM what went wrong, and returns
the root cause, the log lines that prove it, and a confidence score.

## End-to-end demo

```bash
docker compose -f deploy/docker-compose.yml --profile observability up -d   # once
scripts/demo.sh            # about 8 minutes; add --keep to leave the UI running on :8000
```

The script plays a whole incident on the local stack, with nothing mocked between the alert and the report:

1. starts the API (:8000), the worker and a local GitHub/Slack stand-in (`scripts/publish_stub.py`);
2. deploys shop v1 and sends it orders, then rolls out shop v2, whose checkout reads a renamed config key;
3. Prometheus's `ServiceErrorRateHigh` fires, Alertmanager posts it to `/webhooks/alertmanager`, and the
   incident's investigation starts;
4. checks the report: valid, names the v2 commit and `charge_card`, and every cited evidence id exists;
5. accepts the hypotheses, marks the report reviewed, publishes it, and prints the GitHub issue.

It uses `AGENT_MODEL=heuristic`, the free scripted model, unless you set `AGENT_MODEL=claude-opus-5-5`
(with `ant auth login` or `ANTHROPIC_API_KEY`; that run costs money). `PUBLISH=real` publishes to your
`PUBLISH_GITHUB_REPO` / `SLACK_WEBHOOK_URL` instead of the stand-in. A recorded run is in
[docs/demo-run.txt](docs/demo-run.txt).

## Architecture

```mermaid
flowchart LR
    client([Client / curl / Swagger UI])

    subgraph apiproc["API process: fastapi dev src/rca/api/app.py"]
        subgraph api["api/ (HTTP layer)"]
            factory["factory.py<br/>create_app() · lifespan"]
            mw["middleware.py<br/>request_id · request logs"]
            routes["routes.py<br/>/health · /logs/search · /rca"]
            incidents["incidents.py<br/>/incidents · /investigate"]
        end
        subgraph core["core/ (no web code)"]
            analysis["analysis.py<br/>prompt · validate · retry"]
            reader["log_reader.py"]
            llm["llm.py"]
        end
        dbq["db/incidents.py<br/>queries"]
    end

    subgraph workerproc["Worker process: arq rca.worker.WorkerSettings"]
        jobs["jobs.py<br/>investigate_incident()"]
    end

    logfile[("logs/app.log")]
    postgres[("Postgres<br/>incidents")]
    redis[("Redis<br/>rca:queue")]
    openrouter{{"OpenRouter API"}}

    client --> mw --> routes
    mw --> incidents
    factory -. "builds app, Settings,<br/>JSON logging, DB engine" .-> api
    routes -- "/logs/search" --> reader
    routes -- "/rca" --> analysis
    analysis --> reader --> logfile
    analysis --> llm -- HTTPS --> openrouter
    incidents --> dbq --> postgres
    incidents -- "enqueue job<br/>(job id per incident)" --> redis
    redis -- "job" --> jobs
    jobs -- "running → done" --> postgres
```

Settings come from env vars / `.env` (`config.py`); every process logs JSON lines
(`logging_setup.py`) that carry the `request_id`, including the worker's lines for a job the
request queued.

### Request flow for `POST /rca`

```
            POST /rca {start, end}
                     │
                     ▼
┌──────────────────────────────────────────┐
│ api/routes.py  (FastAPI)                 │
│   validates the request (models.py),     │
│   checks the log file exists,            │
│   maps errors to 404 / 422 / 502         │
└────────────────────┬─────────────────────┘
                     ▼
┌──────────────────────────────────────────┐      ┌──────────────────┐
│ core/analysis.py  analyze(start, end)    │─────▶│ core/log_reader  │
│   1. read the window ────────────────────┼──────│ read_window()    │◀── logs/app.log
│   2. number each line  "131| ..."        │      │ (≤300 lines)     │
│   3. ask the LLM for JSON                │      └──────────────────┘
│   4. validate it (Pydantic)              │      ┌──────────────────┐
│   5. map line numbers → real log lines   │─────▶│ core/llm.py      │──▶ OpenRouter
│   retry once with the error if invalid   │      │ complete()       │    (OpenAI SDK)
└────────────────────┬─────────────────────┘      └──────────────────┘
                     ▼
     {root_cause, evidence_lines, confidence}
```

### Layout

```
src/rca/
├── config.py          Settings (pydantic-settings) from env / .env; get_settings()
│                      DatabaseSettings: just DATABASE_URL, used by Alembic
├── logging_setup.py   configure_logging(): every log line as JSON on stdout (structlog)
├── jobs.py            background jobs: investigate_incident(); queue name and job ids
├── worker.py          arq WorkerSettings: `uv run arq rca.worker.WorkerSettings`
├── api/               HTTP layer: knows FastAPI, no analysis logic
│   ├── app.py         the `app` instance that `fastapi dev` serves
│   ├── deps.py        shared dependencies: AppSettings, LogFile, DbSession
│   ├── factory.py     create_app(settings=None) + lifespan (DB engine open/close)
│   ├── incidents.py   /incidents: create, get, list (paginated)
│   ├── repos.py       /repos: register, list, get, sync
│   ├── graph.py       /repos/{id}/graph: read-only code graph queries
│   ├── middleware.py  request_id per request: on every log line and in X-Request-ID
│   └── routes.py      /health, /logs/search, /rca; turns core errors into status codes
├── code/              reading source code into a graph (no database code here)
│   ├── outline.py     functions/classes/methods with line ranges (ast); the parser's test oracle
│   ├── parsers/       repo checkout -> normalized NodeRecord/EdgeRecord (see "Parsing a repo")
│   │   ├── records.py     SymbolKind, RelKind, Provenance, NodeRecord, EdgeRecord, ParseResult
│   │   ├── base.py        the Parser interface
│   │   ├── crg.py         code-review-graph adapter: run it, convert its graph.db
│   │   └── python_extras.py  ast: decorator start lines, FastAPI routes
│   ├── logs.py        logger calls -> templates -> regexes (see "Log templates")
│   └── links/         cross-service links (see "Cross-service links")
│       ├── detect.py      HTTP calls/routes, Kafka topics, databases (Python ast, Java regex)
│       └── overlay.py     overlay.yaml: curated links that win over detection
├── graph/             the code graph in Neo4j
│   ├── driver.py      make_driver(settings)
│   ├── store.py       schema, load_release() / load_release_incremental(), release_graph()
│   ├── queries.py     GraphReader: release-pinned lookups, BFS callers/callees, paths, flows, changes
│   ├── runtime.py     services, deployments, incidents mirrored from Postgres; incident -> changes walk
│   ├── service.py     shared by the HTTP API and the MCP server: repo lookup, pinned reader, source, search
│   ├── embeddings.py  one vector per unique symbol body (fastembed or hash), Neo4j vector index, search
│   └── indexer.py     GraphIndexer: parse a checkout (full or incremental), load it as a release, embed
├── mcp_server.py      the graph tools as an MCP server (streamable HTTP, bearer token, audit log)
├── connectors/        read-only clients: loki.py, prometheus.py, k8s.py, github.py (http.py: retries)
├── correlate/         log_matcher.py: a raw log line -> its LogStatement -> the function
├── core/              logic: no FastAPI, reusable from scripts, workers, a CLI
│   ├── analysis.py    analyze(): prompt, LLM call, validation, retry
│   ├── log_reader.py  read_window() and search() over the log file
│   ├── llm.py         thin OpenRouter client; the only code that talks to the network
│   └── models.py      Pydantic models: RCA, incident and repo request/response bodies
├── db/                Postgres: SQLAlchemy 2.0 async
│   ├── base.py        declarative Base with a constraint naming convention
│   ├── incidents.py   incident queries: create, get, list with filters (caller commits)
│   ├── models.py      ORM tables: Incident, Repo
│   ├── repos.py       repo registry queries (caller commits)
│   └── session.py     make_engine(), make_session_factory()
└── repos/             registered git repos; history.py: commits since the previous release, touched lines
    ├── git.py         safe git CLI wrappers: remote_head (ls-remote), sync_checkout (clone/fetch)
    └── sync.py        sync_repo job: skip if unchanged, else clone/fetch and index new releases
migrations/            Alembic: env.py (async, reads DATABASE_URL) and versions/
alembic.ini            Alembic logging only; the rest is [tool.alembic] in pyproject.toml
samples/shop/           sample service for the agent to investigate (tags shop-v1 good, shop-v2 broken)
docs/adr/              architecture decisions (0001: code-review-graph as the parser, behind an adapter)
deploy/
└── docker-compose.yml local Postgres (pgvector) + Redis, with volumes and healthchecks
scripts/
├── gen_logs.py        generates a fake log with a DB-timeout incident
└── first_llm_call.py  RCA-4 one-off: summarize 20 lines with llm.complete()
tests/
├── conftest.py        fresh rca_test database per run (migrated); db_session rolled back per test;
│                      neo4j_driver (skipped locally / failing in CI when Neo4j is down)
├── test_api.py        API tests, with the LLM call mocked
├── test_config.py     missing key fails fast; the key is never printed
├── test_db.py         Incident round trip, JSONB query, CHECK constraint, lifespan
├── test_graph.py      Neo4j: idempotent loads, shared symbols, graph as of a release; sync end to end
├── test_links.py      link detectors, overlay rules, two services joined through an HTTP route
├── test_graph_api.py  /graph endpoints on a synced repo: pinning, limits, paths, changes, source jail
├── test_incident_queries.py  db/incidents.py: create, get, pagination, filters
├── test_incidents_api.py     /incidents endpoints: 201/404/422, pagination, filters
├── test_investigations.py    /investigate rules, the job, a real arq worker (burst mode)
├── test_logging.py    one request's JSON log lines share the X-Request-ID
├── test_outline.py    ast outline: methods, async, decorators, nested classes
├── test_parsers.py    graph.db conversion (handmade db) + real crg runs on Python/Java fixtures
├── test_repos.py      /repos rules (fake queue) and sync_repo against local git repos
└── gitutil.py         helpers that build small git repos for tests
```

`create_app()` builds a fresh app each call, so tests (or a future worker) can pass their own
`Settings` instead of patching globals or needing a real `.env`.

### Design decisions

- **The LLM returns line numbers, not log text.** Each line is sent as `131| <text>`, the model
  answers with `evidence_line_numbers`, and the server looks up the real lines. Numbers that
  aren't in the window are dropped. The evidence in a response is always text that really is
  in the log, never something the model made up.
- **Strict output, one retry.** The reply must be a JSON object that passes `LLMVerdict`
  validation (non-empty root cause, at least one line number, confidence 0–1). If it doesn't,
  the error is sent back to the model once. A second failure is a `502`.
- **Tolerant parsing.** `<think>` blocks and code fences around the JSON are stripped, so
  reasoning models work too.
- **Bounded input.** A window with more than 300 lines is rejected with `422` instead of
  sending a huge prompt.
- **Tracebacks stay with their error.** Lines without a timestamp inherit the previous line's
  time, so a traceback is never split from the error that caused it.

## Requirements

- Python 3.12+
- [uv](https://docs.astral.sh/uv/)
- An [OpenRouter](https://openrouter.ai) API key (free models work)
- Docker with Compose (Docker Desktop, or Colima + `docker-compose`), for Postgres and Redis.
  The current API doesn't use them yet.

## Local services (Postgres, Redis, Neo4j)

```bash
docker compose -f deploy/docker-compose.yml up -d    # start in the background
docker compose -f deploy/docker-compose.yml ps       # wait until all show (healthy)
docker compose -f deploy/docker-compose.yml down     # stop; data is kept (add -v to delete it)
```

| Service | Image | Address | Notes |
|---------|-------|---------|-------|
| Postgres 17 | `pgvector/pgvector:pg17` | `127.0.0.1:5432`, user/password/db `rca` | pgvector available: `CREATE EXTENSION vector;` |
| Redis 8 | `redis:8-alpine` | `127.0.0.1:6379` | append-only file on, so data survives restarts |
| Neo4j 5 | `neo4j:5.26-community` | bolt `127.0.0.1:7687`, UI `127.0.0.1:7474`, user `neo4j` / `rca-dev-password` | the code graph |

### Observability profile: the shop's logs in Loki

```bash
deploy/shop/build.sh                     # rca-shop:v1 and rca-shop:v2, each from its git tag
docker compose -f deploy/docker-compose.yml --profile observability up -d
uv run python samples/shop/traffic.py --orders 20 --url http://127.0.0.1:8001
SHOP_VERSION=v1 docker compose -f deploy/docker-compose.yml --profile observability up -d shop  # roll back
```

| Service | Image | Address | Notes |
|---------|-------|---------|-------|
| shop | `rca-shop:${SHOP_VERSION:-v2}` | `127.0.0.1:8001` | the sample shop at one release (v2 fails every checkout) |
| Loki 3.5 | `grafana/loki:3.5.0` | `127.0.0.1:3100` | logs, kept 7 days |
| Alloy 1.9 | `grafana/alloy:v1.9.1` | UI `127.0.0.1:12345` | ships logs of containers labelled `com.rca.service` |
| Prometheus 3.4 | `prom/prometheus:v3.4.0` | `127.0.0.1:9090` | scrapes the shop's `/metrics` every 5 s, kept 7 days |
| Grafana 12 | `grafana/grafana:12.0.0` | `127.0.0.1:3000` | no login locally; Loki and Prometheus are provisioned |

In Grafana, Explore -> `{service="shop"}` shows the shop's logs. Alloy labels each entry with
`service`, `version` (the image's release), `container`, `level` and `logger` (`checkout`,
`payment`, ...), parsed from the line. Every line the shop prints starts with a timestamp
(uvicorn's are reformatted by `deploy/shop/logging.json`), so a traceback's lines are joined to
the entry they belong to: `{service="shop", level="ERROR"}` returns one entry per failure, with
its traceback. The profile uses about 300 MB on top of the default stack.

Each shop image runs `deploy/shop/metrics.py`: the release's `app.py`, imported unchanged, plus
`/metrics` with `http_requests_total{method, route, status}`,
`http_request_duration_seconds{method, route}` (histogram) and `shop_build_info{version}`.
Prometheus adds `service="shop"`, the same label the logs carry.

Data lives in the named volumes `rca_pgdata`, `rca_redisdata` and `rca_neo4jdata`. All ports
bind to localhost only. To change the credentials or ports, set `POSTGRES_USER`,
`POSTGRES_PASSWORD`, `POSTGRES_DB`, `POSTGRES_PORT`, `REDIS_PORT`, `NEO4J_PASSWORD`,
`NEO4J_BOLT_PORT` or `NEO4J_HTTP_PORT` in your shell or in `deploy/.env` (gitignored).

```bash
docker compose -f deploy/docker-compose.yml exec postgres psql -U rca -d rca   # SQL shell
docker compose -f deploy/docker-compose.yml exec redis redis-cli               # Redis shell
```

## Database and migrations

Tables are SQLAlchemy 2.0 models in `src/rca/db/models.py`; Alembic turns model changes into
migration files in `migrations/versions/`. Alembic reads `DATABASE_URL` (or the compose default),
not `alembic.ini`, and doesn't need `OPENROUTER_API_KEY`.

```bash
uv run alembic upgrade head        # apply all migrations (creates the incidents table)
uv run alembic downgrade -1        # undo the latest migration
uv run alembic current             # which migration the database is at
uv run alembic upgrade head --sql  # print the SQL instead of running it
```

After changing a model:

```bash
uv run alembic revision --autogenerate -m "add severity to incidents"
# read the new file in migrations/versions/ and fix it if needed: autogenerate can't detect
# renames, for example (it sees a drop and an add)
uv run alembic upgrade head
uv run alembic check               # "No new upgrade operations detected" = DB matches the models
```

`incidents` columns: `id` (UUID), `title`, `service` (indexed), `started_at` (timestamptz, indexed),
`status` (`open` / `investigating` / `resolved`, enforced by a CHECK constraint), `context_pack`
(JSONB), `created_at`, `updated_at`.

## Setup

```bash
uv sync
echo 'OPENROUTER_API_KEY=sk-or-...' > .env
```

## Configuration

Settings are read from environment variables, then `.env` in the project root (env vars win).
`.env` is gitignored; never commit it.

| Variable | Required | Default | Meaning |
|----------|----------|---------|---------|
| `OPENROUTER_API_KEY` | yes | | OpenRouter API key. Held as a `SecretStr`, so it prints as `**********` |
| `LLM_MODEL` | no | `openrouter/free` | Model id, e.g. `anthropic/claude-opus-5.5` (paid). `openrouter/free` routes to a random free model |
| `ENV` | no | `dev` | `dev`, `test` or `prod` |
| `LOG_FILE` | no | `logs/app.log` | Log file to analyze |
| `LOG_LEVEL` | no | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `DATABASE_URL` | no | `postgresql+asyncpg://rca:rca@127.0.0.1:5432/rca` | Postgres URL (the compose service by default). Held as a `SecretStr` |
| `REDIS_URL` | no | `redis://127.0.0.1:6379/0` | Redis for the job queue (the compose service by default). Held as a `SecretStr` |
| `REPO_CACHE_DIR` | no | `.cache/repos` | Where the worker clones registered repos (gitignored) |
| `GRAPH_CACHE_DIR` | no | `.cache/graphs` | The parser's working data (code-review-graph's graph.db), per repo |
| `PARSER_BIN` | no | `code-review-graph` | The parser executable (`uv tool install code-review-graph==2.4.0`) |
| `NEO4J_URL` | no | `bolt://127.0.0.1:7687` | The code graph (the compose service by default) |
| `OVERLAY_FILE` | no | `overlay.yaml` | Curated cross-service links (optional; see overlay.example.yaml) |
| `NEO4J_USER` / `NEO4J_PASSWORD` | no | `neo4j` / `rca-dev-password` | Neo4j login. The password is a `SecretStr` |
| `EMBEDDINGS` | no | `fastembed` | `fastembed` (local ONNX model, downloaded once to `.cache/models`), `hash` (token hashing, for tests) or `off` |
| `EMBEDDING_MODEL` | no | `BAAI/bge-small-en-v1.5` | The fastembed model (384 dimensions) |
| `MCP_TOKEN` | for the MCP server | | Bearer token clients must send (16+ characters). Pass it in the environment; don't put it in `.env` files you share |
| `MCP_HOST` / `MCP_PORT` | no | `127.0.0.1` / `8090` | Where the MCP server listens |
| `RCA_GIT_TOKEN_<NAME>` | no | | Access tokens for private repos; a repo's `auth_ref` names one of these |

A missing or invalid setting stops the app at startup with a message saying what to fix:

```
rca.config.ConfigError: Invalid settings:
  OPENROUTER_API_KEY: Field required
Set them as environment variables or in /path/to/project/.env
```

## Run

```bash
uv run fastapi dev src/rca/api/app.py      # the API
uv run arq rca.worker.WorkerSettings       # the worker, in a second terminal (for /investigate)
```

The API runs at http://127.0.0.1:8000, with interactive docs at http://127.0.0.1:8000/docs.

```bash
curl -X POST http://127.0.0.1:8000/rca \
  -H 'Content-Type: application/json' \
  -d '{"start": "2026-12-07T14:25:00", "end": "2026-12-07T14:40:00"}'
```

```json
{
  "root_cause": "Queries on the orders table timed out after 5000ms in db.execute, called from payment.charge_card, so charges and checkouts failed.",
  "evidence_lines": [
    {"line_no": 131, "text": "2026-12-07 14:32:06 ERROR [payment] sim-0088 Charge failed order_id=3712: database timeout"},
    {"line_no": 136, "text": "Traceback (most recent call last):"}
  ],
  "confidence": 0.9
}
```

(Shortened; the model's wording varies. Free models can take up to a minute.)

## Logging

Every log line is one JSON object on stdout, including uvicorn's. Each request gets a
`request_id` that is added to every line logged while handling it and returned in the
`X-Request-ID` response header. A caller's own `X-Request-ID` is reused if it is 1–64 characters
of `A-Z a-z 0-9 . _ -`; otherwise a new one is generated. One `POST /rca` (abridged):

```json
{"event": "request started", "method": "POST", "path": "/rca", "request_id": "521d1e8f…", "level": "info", "logger": "rca.api.middleware", "timestamp": "2026-12-09T17:05:07.514578Z"}
{"event": "rca window read", "lines": 70, "window_start": "2026-12-07T14:25:00", "window_end": "2026-12-07T14:40:00", "request_id": "521d1e8f…"}
{"event": "llm attempt failed", "attempt": 1, "max_attempts": 2, "error": "no JSON object in the reply", "request_id": "521d1e8f…", "level": "warning"}
{"event": "llm attempt ok", "attempt": 2, "model": "…", "tokens_in": 1200, "tokens_out": 80, "duration_ms": 41230.5, "confidence": 0.9, "evidence_lines": 6, "request_id": "521d1e8f…"}
{"event": "request finished", "status": 200, "duration_ms": 41240.1, "request_id": "521d1e8f…"}
```

To follow one request: `uv run fastapi dev src/rca/api/app.py | grep 521d1e8f`, or pipe through
`jq 'select(.request_id == "521d1e8f…")'`. Query strings and exception locals are never logged.

## Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/health` | Health check |
| GET | `/logs/search?q=&limit=` | Case-insensitive text search over the log (`limit` 1–1000, default 100) |
| POST | `/rca` | Root cause analysis for `{start, end}` (local times, no timezone, like the log) |
| POST | `/incidents` | Create an incident; `201` with a `Location` header |
| GET | `/incidents/{id}` | One incident, including `context_pack`; `404` if unknown |
| GET | `/incidents?limit=&offset=&service=&status=` | Incidents, newest `started_at` first (`limit` 1–100, default 20) |
| POST | `/incidents/{id}/investigate` | Start a background investigation; `202` if started, `200` if one is already queued/running/done |
| POST | `/repos` | Register a git repo and start its first sync; `201` (see "Repos") |
| GET | `/repos`, `/repos/{id}` | Registered repos with their sync status |
| POST | `/repos/{id}/sync?ref=&reindex=` | Fetch and index new commits/releases; `202`, or `200` if one is already running |
| GET | `/repos/{id}/graph/...` | Read-only code graph queries (see "Querying the code graph") |
| POST / GET | `/services` | Register a service built from a repo / list them (see "Runtime layer") |
| POST / GET | `/deployments` | Record a rollout (CI/CD) / list them, newest first (`service`, `env`, `limit` ≤ 500) |
| GET | `/incidents/{id}/changes` | What the deployment live when the incident started changed (`env` optional) |
| GET | `/incidents/{id}/similar`, `/incidents/similar?service=` or `?repo=&symbol=` | Past incidents on the same service or suspecting the same code |

`/rca` errors:

| Status | When |
|--------|------|
| 404 | Log file missing, or no log lines in the window |
| 422 | Bad request (`end` before `start`, timezone given) or more than 300 lines in the window |
| 502 | The LLM failed or gave no valid answer after 2 attempts |

### Incidents

Needs Postgres running and migrated (see [Database and migrations](#database-and-migrations)).

```bash
curl -X POST http://127.0.0.1:8000/incidents -H 'Content-Type: application/json' -d '{
  "title": "Checkout failing: orders DB timeouts", "service": "payment",
  "started_at": "2026-12-07T14:32:06Z", "context_pack": {"first_error_line": 131}}'
```

- `title` (1–200 chars), `service` (1–100) and `started_at` are required. `started_at` must
  include a timezone (`Z` or `+05:30`); it is stored and returned as UTC.
- `status` is `open` (default), `investigating` or `resolved`. `context_pack` is any JSON object
  (default `{}`). Unknown fields are rejected with `422`.
- `id`, `created_at` and `updated_at` are set by the server.

`GET /incidents` returns `{"items": [...], "total": 2, "limit": 20, "offset": 0}`. Items leave
out `context_pack`; get one incident for that. Next page: `offset + limit`, until
`offset >= total`. Filter with `service=payment` and/or `status=open`.

### Background investigations

`POST /incidents/{id}/investigate` puts a job on the Redis queue and returns at once; the worker
process runs it. Follow progress with `GET /incidents/{id}`: `investigation_status` goes
`queued` → `running` → `done` (or `failed`), and the incident's `status` becomes `investigating`.
For now the job only simulates work for a few seconds; the real analysis comes later.

It is safe to call repeatedly (idempotent):

| Current `investigation_status` | Result |
|---|---|
| `null` (never investigated) or `failed` | starts one: `202`, `"enqueued": true` |
| `queued`, `running` or `done` | nothing new: `200`, `"enqueued": false` |

Postgres decides this with a single `UPDATE ... WHERE`, so two requests at the same moment can't
both start one, and arq refuses a second job with the same id (`investigate:<incident id>`). If
Redis is down the endpoint returns `503` and leaves the status as it was, so you can retry.

### Repos

The agent learns a codebase from git. Register a repo once; the worker clones it into
`REPO_CACHE_DIR/<name>`, and `POST /repos/{id}/sync` brings it up to date later.

```bash
# a local path (dev only; refused when ENV=prod), indexing one folder inside it
curl -X POST localhost:8000/repos -H 'content-type: application/json' \
  -d '{"name": "shop", "url": "/path/to/rca agent", "subdir": "samples/shop", "release_pattern": "shop-v*"}'
# a public remote
curl -X POST localhost:8000/repos -H 'content-type: application/json' \
  -d '{"name": "spring-petclinic", "url": "https://github.com/spring-projects/spring-petclinic.git"}'
curl localhost:8000/repos                                  # sync_status: pending -> syncing -> ready | failed
curl -X POST 'localhost:8000/repos/<id>/sync?ref=shop-v1'  # a branch, tag or sha; default: default_branch
curl -X POST 'localhost:8000/repos/<id>/sync?reindex=true' # parse + load again (e.g. after editing overlay.yaml)
```

| Field | Meaning |
|---|---|
| `url` | `https://`, `ssh://`, `git@host:path`, `file://` or an absolute local path. No credentials in it |
| `default_branch` | what a sync checks out when no `ref` is given (default `main`) |
| `subdir` | index only this folder of the repo |
| `release_pattern` | glob for the tags that are releases, e.g. `shop-v*` |
| `auth_ref` | for private repos: the *name* of an env var `RCA_GIT_TOKEN_...` holding the token |

A sync first asks the remote for the ref's commit (`git ls-remote`); if the checkout is already
at it and every release is already in the code graph, nothing happens (`sync skipped: unchanged`
in the worker log). Otherwise it clones (first time) or fetches, checks out that commit, and
indexes each release the graph doesn't have yet (see "Code graph"). One sync per repo at a time (job id `sync:<id>`).
Git never prompts, only https/ssh/file transports are allowed, and a token reaches git as an
HTTP header through environment variables: never in the URL, `.git/config`, argv or logs.

## Sample shop service

[`samples/shop/`](samples/shop/README.md) is a small separate FastAPI app (checkout -> inventory
-> payment) for the agent to investigate. Tag `shop-v1` works; tag `shop-v2` contains a change
that makes every checkout fail with errors and tracebacks in its log. See its README to run
either version.

## Code outline

`rca.code.outline` uses Python's `ast` module to list the module-level functions, classes and
methods in a file or directory, with their first and last lines:

```bash
uv run python -m rca.code.outline samples/shop
```

```
samples/shop/app.py
     26-35    function       setup_logging
     48-49    class          PaymentDeclined
     ...
    120-122   function       health
    125-137   function       checkout
```

- The start line includes decorators (`health` starts at its `@app.get` line).
- Functions defined inside other functions are not listed; their parent's range covers them.
- Files with syntax errors are reported, the rest are still processed, and the exit code is 1.
- `__pycache__` and hidden directories (such as `.venv`) are skipped.

## Parsing a repo

A parser turns a checkout into normalized records: nodes (`file`, `class`, `function`, `test`,
`endpoint`, `config`) and edges (`CONTAINS`, `IMPORTS`, `CALLS`, `INHERITS`, `INJECTS`, `HANDLES`,
`TESTED_BY`, `DEPENDS_ON_CONFIG`), with paths relative to the repo root and a confidence and
provenance on every edge. The first parser wraps [code-review-graph](docs/adr/0001-parser.md)
(tree-sitter, many languages), installed as a separate pinned tool:

```bash
uv tool install code-review-graph==2.4.0
uv run python -m rca.code.parsers .cache/repos/shop --subdir samples/shop
# code-review-graph 2.4.0: 15 nodes, 21 edges
#   node endpoint   2      <- FastAPI routes, found by our ast pass
#   ...
#   dropped unresolved CALLS  68   <- library calls crg couldn't resolve: counted, not stored
uv run python -m rca.code.parsers .cache/repos/spring-petclinic --json > records.jsonl
```

What the adapter adds to crg's output: repo-relative paths; unresolved calls dropped (ambiguous
ones kept with confidence < 1); INHERITS/INJECTS targets resolved from Java's fully qualified type
names (or a unique class name, confidence 0.8); Python start lines that include decorators;
FastAPI routes as `endpoint` nodes with `HANDLES` edges; a `content_hash` per symbol (its source
text, so a moved but unchanged function keeps its hash). The same input always gives identical
output. crg's database lives outside the checkout (`--data-dir`).

## Code graph (Neo4j)

Every sync parses the commits the graph doesn't have yet and loads them into Neo4j as releases:
the default branch's head, plus each tag matching the repo's `release_pattern` (the newest 50).

```
(:Repo {id, name})-[:HAS_RELEASE]->(:Release {uid, repo_id, sha, refs, parser, loaded_at})
(:Release)-[:HAS {path, start_line, end_line, content_hash, attrs}]->(:Symbol {uid, repo_id, qualname, kind, name})
(:Symbol)-[:CALLS|CONTAINS|IMPORTS|INHERITS|INJECTS|HANDLES|TESTED_BY|DEPENDS_ON_CONFIG
           {releases: [sha, ...], confidence, provenance}]->(:Symbol)
```

A `Symbol` is one thing in the code (`uid` = `<repo id>|<qualname>`), shared by every release
that has it; where it sits and what its code looks like in a release are on that release's
`HAS`. So shop-v1 and shop-v2 share every function, and only `charge_card`'s `content_hash`
differs between them. A code edge lists the releases it exists in. Loading the same release
twice changes nothing (constraints + `MERGE`, one transaction per release).

**Incremental updates.** The parser remembers which commit it last parsed
(`GRAPH_CACHE_DIR/<repo>/parsed_sha`). When that commit is already a release in the graph, the next
release is built from it: `git diff` lists the changed files, code-review-graph re-parses only
those (`update --base`), symbols and edges in unchanged files are copied from the base release in
two queries, and only the changed files' symbols and edges are written. The result is exactly
what a full load gives (tested). It falls back to a full parse on the first index, after a failed
parse, when the base commit is gone (force-push), or when more than 500 files changed. Each
release logs how it went:

```json
{"event": "release indexed", "mode": "incremental", "changed_files": 1, "parsed_files": 1,
 "nodes": 403, "edges": 755, "parse_seconds": 0.44, "load_seconds": 0.34}
```

Open the browser UI at http://127.0.0.1:7474 (user `neo4j`, password `rca-dev-password`), or:

```bash
docker compose -f deploy/docker-compose.yml exec neo4j cypher-shell -u neo4j -p rca-dev-password
```

```cypher
// the graph as of shop-v1: who calls charge_card in that release
MATCH (r:Release) WHERE 'shop-v1' IN r.refs
MATCH (r)-[:HAS]->(a:Symbol)-[e:CALLS]->(b:Symbol {name: 'charge_card'})<-[:HAS]-(r)
WHERE r.sha IN e.releases
RETURN a.name, b.name;

// what changed between two releases
MATCH (r1:Release) WHERE 'shop-v1' IN r1.refs
MATCH (r2:Release) WHERE 'shop-v2' IN r2.refs
MATCH (r1)-[h1:HAS]->(s:Symbol)<-[h2:HAS]-(r2) WHERE h1.content_hash <> h2.content_hash
RETURN s.qualname;
```

## Cross-service links

Services meet through shared interface nodes. Each relationship points the way a request or
data flows, so a call across services is one directed path:

```
(caller)-[:CALLS_HTTP]->(:HttpRoute {name: "POST /stock/{}/reserve"})-[:HANDLED_BY]->(handler in another repo)
(producer)-[:PRODUCES]->(:Topic {name: "orders.created"})-[:CONSUMED_BY]->(consumer)
(code)-[:READS|WRITES]->(:Database {name: "petclinic"})
```

(The ticket named the inbound ones EXPOSES and CONSUMES; they are stored as route→handler and
topic→consumer so paths need no direction changes.) Paths are normalized so both sides meet:
`/stock/{item}/reserve/` and `f"{BASE}/stock/{sku}/reserve"` are both `/stock/{}/reserve`.

| Found by | What |
|---|---|
| the parser's endpoints | routes a service serves: Spring `@*Mapping`, FastAPI `@app/@router.<verb>` (with `APIRouter(prefix=...)`) |
| Python `ast` | `x.get/post/...("/path" or f"{BASE}/path")`, `producer.send("topic")`, `KafkaConsumer("topic")`, `create_engine("...://.../db")` |
| Java regex | RestTemplate `getForObject/postForEntity/exchange`, WebClient `.get().uri(...)`, `kafkaTemplate.send`, `@KafkaListener(topics=...)` |
| Spring config | Spring Data repositories `READS`/`WRITES` the database named in `spring.datasource.url` (including `${ENV:default}`) |

Every link carries `provenance` (`parsed` for routes from endpoints, `inferred` for detected calls,
`curated` for overlay rows), a `confidence` and the `evidence` it came from, e.g.
`httpx.post('{}/stock/{}/reserve') at services/checkout/app.py:11`. Known limits: a URL built in
another function is seen only as `{}`; routes are matched by method and path, not host, so two
services serving the same path (like `/health`) both match.

**Overlay.** `overlay.yaml` (path: `OVERLAY_FILE`; see [overlay.example.yaml](overlay.example.yaml))
adds links that detection can't see and wins over it: a row replaces every detected link of the
same kind from that symbol; `suppress` rows delete one. It is applied when a release is indexed,
so after editing it run `POST /repos/{id}/sync?reindex=true`.

```cypher
// a checkout call that ends in the inventory service's code
MATCH p = (a:Symbol)-[:CALLS*0..3]->()-[:CALLS_HTTP]->(r:HttpRoute)-[:HANDLED_BY]->(h:Symbol)
WHERE a.name = 'checkout' AND a.repo_id <> h.repo_id
RETURN [n IN nodes(p) | coalesce(n.qualname, n.name)] AS path
```

## Querying the code graph

Read-only endpoints under `/repos/{id}/graph`, each answered **as of one release**: `release` is a
sha, a sha prefix, a tag or a branch (default: the repo's last synced commit). When a path crosses
into another repo (through a route or topic), that repo is read at its last synced commit. A
`symbol` is a qualname (`samples/shop/app.py::charge_card`) or a short name if only one symbol
has it (otherwise `409` lists the candidates).

| Endpoint | Answers | Limits |
|---|---|---|
| `GET symbols?q=` | symbols by qualname or name (exact first, then name prefix) | `limit` ≤ 100 |
| `GET callers?symbol=&depth=` | who calls it, and who calls them; `via` shows each chain | `depth` ≤ 6, `limit` ≤ 500 |
| `GET callees?symbol=&depth=` | what it calls, transitively | same |
| `GET path?from=&to=&to_repo=` | shortest call path between two symbols, through routes/topics | `max_depth` ≤ 10 |
| `GET flows?depth=` | entry points (route handlers, topic consumers, `main`) and what each calls | `limit` ≤ 100 entries, `steps` ≤ 200 |
| `GET impact?symbol=` | callers across services, the routes/topics that reach it, tests of it and its callers | `depth` ≤ 6, `limit` ≤ 500 |
| `GET changes?from=&to=&kind=` | symbols added, removed or modified (code changed) between two releases | `limit` ≤ 500 |
| `GET source?symbol=` or `?path=&start=&end=` | source lines at that release, from git objects | ≤ 400 lines |
| `GET search?q=` | functions, classes and tests whose code matches a description (semantic search) | `limit` ≤ 50 |

`cross_service=false` on callers/callees/flows keeps to plain `CALLS` edges. Results say
`truncated: true` when a limit cut them short. `source` reads `git show <sha>:<path>` from the
repo's clone, and only for paths that are files in that release's graph, so `../`, absolute paths,
`.env` or anything the parser didn't index are `404`.

```bash
B=localhost:8000/repos/<shop id>/graph
curl "$B/callers?symbol=charge_card&depth=2&release=shop-v1"
# place_order (depth 1), checkout (depth 2, via checkout -> place_order -> charge_card)
curl "$B/changes?from=shop-v1&to=shop-v2"
# modified samples/shop/app.py, modified samples/shop/app.py::charge_card
curl "$B/path?from=samples/shop/traffic.py::main&to=charge_card"
# main -> POST /checkout -> checkout -> place_order -> charge_card
curl "$B/source?symbol=charge_card&release=shop-v1"
curl "$B/search?q=charge+the+customer+card"
# charge_card first (score ~0.88)
```

**Semantic search.** When a release is indexed, each function, class and test body is embedded
once, keyed by `(model, content hash)`: a body that didn't change between releases (or exists in
two repos) reuses its vector, so re-indexing embeds only changed bodies (the indexer reports
`embedded` and `embeddings_reused`). Vectors live on `Body` nodes in a Neo4j cosine vector index
(`body_embedding`); a search asks the index for nearest bodies and keeps those in the release.

## Log templates

Each release's logger calls are found when it is indexed (`rca/code/logs.py`) and stored as
`LogStatement` nodes: `(function)-[:LOGS {releases}]->(:LogStatement {template, regex, static,
level, logger})`, with `(:Release)-[:HAS_LOG {path, line}]` saying where each one is in that
release. A statement keeps its node while its function, level and message stay the same.

| Written as | Template | Regex |
|---|---|---|
| Python `log.error("payment failed for %s", x)` | `payment failed for %s` | `payment failed for (.+)` |
| `log.info("for {}".format(x))`, `log.info(f"for {x}")`, `log.info("for %s" % x)` | as written | `for (.+)` |
| Java SLF4J `LOG.error("payment failed for {}", id)` | `payment failed for {}` | `payment failed for (.+)` |
| Java `LOG.warn(String.format("code %d", c))`, `"a " + x + " b"` | as written / `a {} b` | `code (.+)`, `a (.+) b` |

A logger is a variable assigned from `getLogger(...)` / `get_logger(...)` (its name is recorded:
`getLogger("payment")` -> `payment`, `getLogger(__name__)` -> the module), or any receiver whose
name contains "log". Levels are normalized (`warn` -> `WARNING`, `exception` -> `ERROR`). A message
with no literal text (`log.info("%s", x)`) is skipped: it would match every line. `static` holds
the template's literal words, for a cheap prefilter before trying regexes.

## Connectors

Read-only clients for the systems an investigation gathers evidence from (`rca/connectors/`).
Each has a timeout, retries timeouts, connection errors, 429 and 5xx with backoff (not other
4xx), and hard caps that refuse an oversized question before it is sent (`QueryRejected`).

**Loki** (`connectors/loki.py`):

```python
async with LokiClient.from_settings(settings) as loki:
    result = await loki.query_range('{service="shop"} |= "ERROR"', start, end, limit=200)
for entry in result.lines:          # newest first; entry.timestamp, entry.line, entry.labels
    ...
result.truncated                    # True when the limit was reached
```

Only log queries (a `{...}` selector plus filters) are allowed. The window must be at most
`LOKI_MAX_WINDOW_MINUTES` (default 360) and the limit at most `LOKI_MAX_LINES` (5000).
`LOKI_URL` defaults to the compose service and `LOKI_TIMEOUT_S` is 10 seconds.

**Prometheus** (`connectors/prometheus.py`):

```python
async with PrometheusClient.from_settings(settings) as prom:
    result = await prom.query_range('sum(rate(http_requests_total[1m]))', start, end)  # step chosen
    health = await prom.service_health("shop", start, end)
health.error_pct.series, health.error_pct.max, health.request_rate.latest, health.p99_seconds.mean
```

`service_health` reads the request rate (req/s), the error percentage (5xx) and the p99
latency of one service. With no `step`, the finest step is used that keeps each series at or
under 1100 points (never below the 5 s scrape interval). The window is capped at
`PROMETHEUS_MAX_WINDOW_MINUTES` (default 1440), and at most 200 series are returned
(`truncated` says when more came back). Rolling the shop from v1 to v2 shows the bug as an error
spike:

```
16:30:06 rate=0.74/s err=  0.0%   <- v2 deployed
16:30:21 rate=0.82/s err= 15.8%
16:30:51 rate=0.83/s err= 54.5%
16:31:21 rate=0.82/s err= 88.9%   (the rest are the healthcheck's 200s)
```

**Kubernetes** (`connectors/k8s.py`), with the shop in a local kind cluster:

```bash
brew install kind                         # once
deploy/k8s/up.sh                          # cluster "rca", shop at v1, read-only ServiceAccount
kubectl --context kind-rca -n shop set image deployment/shop shop=rca-shop:v2
export K8S_API_URL=$(cat .cache/k8s/api_url) K8S_TOKEN_FILE=.cache/k8s/token \
       K8S_CA_FILE=.cache/k8s/ca.crt K8S_NAMESPACE=shop
```

```python
async with K8sClient.from_settings(settings) as k8s:
    await k8s.rollout_history("shop")  # [rev 1 tags=['v1'] replicas=0, rev 2 tags=['v2'] current]
    await k8s.pods("app=shop")         # restarts, state, last_reason ("OOMKilled"?), exit code, image
    await k8s.events(since=start)      # newest first: Killing, BackOff, ScalingReplicaSet, ...
```

The connector authenticates with the `rca-reader` ServiceAccount's token. Its Role
(`deploy/k8s/rbac.yaml`) only allows get/list/watch on pods, events, configmaps, deployments and
replicasets in `shop`, so reading secrets or deleting a pod returns 403. `up.sh` writes the
token, CA and API URL to `.cache/k8s/` (gitignored, mode 600). Inside a cluster, leave the
settings unset and the pod's own ServiceAccount is used. Names and selectors are validated
before sending, and lists are capped at 500 items. The cluster uses about 600 MB;
`kind delete cluster --name rca` removes it.

**GitHub** (`connectors/github.py`):

```python
async with GitHubClient.from_settings(settings, "owner/repo") as gh:
    changes = await gh.changes_between("shop-v1", "shop-v2")   # commits oldest first, each with its diff
    await gh.prs_for_commit(changes.commits[-1].sha)          # the PR(s) containing it
    await gh.commit_diff(sha, path="samples/shop/app.py")     # one file's patch
```

For the sample: `changes_between("shop-v1", "shop-v2")` returns f590dc1, "shop: use clearer
name for payment timeout setting", whose patch replaces `settings["timeout_s"]` with
`settings["timeout_seconds"]`. Use a read-only token in `GITHUB_TOKEN`: a fine-grained token
with Contents and Pull requests set to read, or a workflow's `GITHUB_TOKEN`, which is what CI's
test uses. `repo_slug(url)` turns a registered repo's URL into `owner/repo`. Refs and shas are
validated before sending. At most 50 commits get diffs (the newest), and patches over 20,000
characters are cut (`patch_truncated`). GitHub's 250-commit compare limit is reported as
`truncated`.

## Runtime layer

Services, deployments and incidents live in Postgres and are mirrored into the graph, where they
join the code layer:

```
(:Incident)-[:AFFECTS]->(:Service)-[:BUILT_FROM]->(:Repo)
(:Incident)-[:SUSPECT]->(:Symbol)
(:Deployment {env, ref, sha, time})-[:DEPLOYMENT_OF]->(:Service)
(:Deployment)-[:RUNS]->(:Release)
```

```bash
curl -X POST localhost:8000/services -d '{"name": "shop", "repo": "shop"}' -H 'content-type: application/json'
# CI/CD, after each rollout (ref: a tag, a sha or prefix, or the default branch):
curl -X POST localhost:8000/deployments -H 'content-type: application/json' \
  -d '{"service": "shop", "env": "prod", "ref": "shop-v2", "deployed_at": "2026-12-11T09:00:00Z"}'
# Incidents can name suspect code: "suspects": [{"repo": "shop", "symbol": "samples/shop/app.py::charge_card"}]
curl localhost:8000/incidents/<id>/changes
# the deployment live at started_at, its release, and every function its commits changed:
# charge_card (line 79) by "shop: use clearer name for payment timeout setting", suspected: true
```

A deployment's `ref` is resolved to a release in the code graph when it is recorded. If it isn't
one yet (`sha: null`), it is resolved after the repo's next sync. Each API write updates the
graph right away. The worker also makes the graph match Postgres every 5 minutes (deletes
included), so a graph outage during a write is repaired. Similar incidents score 2 per shared
suspect symbol plus 1 for the same service.

The whole path is one query:

```cypher
MATCH (i:Incident {id: $id})-[:AFFECTS]->(svc:Service)<-[:DEPLOYMENT_OF]-(d:Deployment)-[:RUNS]->(r:Release)
WHERE d.time <= i.started_at
WITH i, svc, d, r ORDER BY d.time DESC LIMIT 1
MATCH (r)-[:INCLUDES]->(c:Commit)<-[m:MODIFIED_BY {release: r.sha}]-(fn:Symbol)
RETURN svc.name, d.ref, r.refs, fn.qualname, m.lines, c.message
```

## Log line -> code

`rca/correlate/log_matcher.py` maps a raw log line to the logger call that printed it, using the
release's `LogStatement` templates (see "Log templates"):

```python
matcher = await load_matcher(driver, repo_id, sha)
m = matcher.match("2026-12-11 09:20:01 ERROR [checkout] order_id=1001 Checkout failed")
m.symbol, m.line, m.captures, m.ambiguous   # samples/shop/app.py::place_order, 104, ('1001',), False
```

1. **Parse.** The line is split into timestamp, level, logger and message. Recognised formats
   are Python's `%(asctime)s %(levelname)s [%(name)s] %(message)s`, Spring Boot's default, and
   any `<timestamp> LEVEL message`. Otherwise the whole line is the message, and patterns may
   match inside it. Only a traceback's first line is used.
2. **Prefilter.** An inverted index maps each template's literal words to the templates that
   use them. Only templates whose words all appear in the message are tried.
3. **Regex.** The candidate's pattern must match the whole message. The most specific wins (most
   literal characters), then the template whose logger name matches, then whose level matches.
   Two different functions still tied are flagged `ambiguous`.

The test runs the real shop at v1 and v2 and takes the truth from Python's log records (the
calling function). It matches each line against the templates indexed for that release and
requires at least 95% of WARNING/ERROR lines, and of all lines, to map to the right function.
On the real container's logs from Loki, 471 of 471 lines matched, including all 68
`Checkout failed` errors to `place_order`.

## Traceback -> code

`rca/correlate/stacktrace.py` parses Python tracebacks out of log text, chained ones included
("The above exception was the direct cause..."), and resolves each frame to a function at the
release that was deployed when the error happened:

```python
deployed = await runtime.deployed_release(driver, "shop", error_time)   # latest deployment before it
resolver = await load_resolver(driver, deployed["repo_id"], deployed["sha"])
[tb] = parse_tracebacks(entry.line)                 # KeyError: 'timeout_seconds'
culprit(resolver.resolve(tb))                       # samples/shop/app.py::charge_card, line 79
```

Frame paths are where the code ran (`/app/app.py` in the container), so each one is matched to
the release file that shares the longest path suffix with it (`samples/shop/app.py`). If no file
matches, two files tie, or the path is under `site-packages`, the frame is external. A frame's
function is the innermost function containing its line in that release. `name_matches` says
whether that function's name agrees with the frame's `in <name>`. `culprit()` is the innermost
frame in the repo's own code.

The shop image writes all its logs to stderr. With stdout and stderr mixed, Docker can
interleave them, and a traceback's last line (`KeyError: ...`) could be shipped as part of the
next entry.

## Deploy timeline

`rca/correlate/deploy_timeline.py` puts what changed in a service in time order: Kubernetes
rollouts, ConfigMap changes, deployments recorded through the API, and the first ERROR line Loki
has in the window.

```bash
curl -s "localhost:8000/incidents/$ID/timeline?before_minutes=60&after_minutes=30" | jq '.events[] | [.time, .summary]'
curl -s "localhost:8000/services/shop/timeline?start=2026-12-11T16:00:00Z&end=2026-12-11T18:00:00Z"
```

- **Rollouts** are the deployment's ReplicaSet revisions (the Kubernetes deployment is named
  after the service). Each image tag is resolved to the commit it was built from: the tag as a
  ref, then `<service>-<tag>` (`rca-shop:v2` -> git tag `shop-v2`). A rollback reuses an old
  ReplicaSet, which keeps its creation time, so it is dated by its "Scaled up replica set" event
  instead. Kubernetes drops events after about an hour; after that the time is flagged
  `approximate`.
- **ConfigMaps** are the ones the pods use (volumes, `envFrom`, `env.valueFrom`). Kubernetes
  keeps no history of them, so the worker saves each new version every minute
  (`snapshot_configs` cron, table `config_snapshots`). Consecutive versions give the changed
  lines, for example `config.toml: +decline_rate = 0.12`.
- Each source is optional. If Kubernetes isn't configured or Loki is down, `warnings` says so
  and the rest of the timeline is still returned.

`running_at_start` is the last rollout or deployment before the window opens.
`deploy_timeline.describe()` turns a timeline into compact rows. An error row carries
`minutes_after_last_rollout`.

In the kind cluster (`deploy/k8s/up.sh`), the shop's settings are the `shop-config`
ConfigMap. An in-cluster Alloy (`deploy/k8s/logging.yaml`) ships the shop pods' logs to the
compose Loki as `{service="shop", cluster="kind"}`.

## Suspects and the context pack

When an incident is opened, a background job (`build_context_pack`) ranks suspect functions
without an LLM and stores the result as `incidents.context_pack`:

1. **Error functions.** The service's ERROR lines in Loki from 10 minutes before the incident
   to 30 minutes after, read at the release that was running:
   - the function that logs each line (log templates);
   - each function in its traceback. The innermost frame in the repo's own code is the
     culprit and counts most.
2. **Changed functions.** What the commits of each release rolled out in the 24 hours before
   the incident modified (deploy timeline: Kubernetes rollouts and recorded deployments).
3. **Score.** A changed function scores for the error evidence on itself (culprit 5, logs 3,
   other frame 1, growing with log10 of the count). It also scores half of the evidence on
   its 1-hop call neighbours. A release older than the one running at the start counts half.

```bash
curl -s localhost:8000/incidents/$ID/context-pack | jq '.suspects[0] | {symbol, score, reasons, commits}'
curl -s -X POST localhost:8000/incidents/$ID/context-pack   # rebuild now
```

The pack also holds:
- the release that was running;
- the timeline rows;
- an error summary: top log templates, and tracebacks grouped by exception and culprit;
- `changed_without_errors`;
- `warnings` for any source that was missing.

## Redaction

`rca/agent/redaction.py` removes personal data and secrets from every tool output before the
model or the evidence store sees it. Each finding becomes `[REDACTED:<kind>]`.

| Kind | What it catches |
|---|---|
| `email` | email addresses |
| `bearer` | `Bearer` / `Basic` / `token` credentials |
| `jwt` | JSON Web Tokens |
| `card` | card numbers that pass the Luhn check |
| `api_key` | Anthropic, OpenAI and OpenRouter, GitHub, AWS, Stripe, Slack, Google and GitLab keys |
| `secret` | values of `password=`, `api_key:`, `client_secret` and similar |
| `url_credentials` | passwords in URLs |
| `private_key` | PEM private-key blocks |

Rules never match a placeholder, so redacting twice changes nothing. Add your own rules as
regexes with `REDACT_PATTERNS='["cust-[0-9]{6}"]'`; an invalid regex is a startup error.

## Evidence

Every tool call an investigation makes is stored in Postgres as evidence. Each call gets an id
(`E1`, `E2`, … in call order). The record holds the tool name, its arguments, the output the
model got, the original size, a truncated flag, an error flag and the duration.
`rca/agent/evidence.py` builds that output:

1. Redact it.
2. Serialise it (JSON for anything that isn't a string).
3. Trim it to 8,000 characters, with a note telling the model to narrow the query.
4. Return it as `[E12] <tool>\n<output>`. The report must cite these ids (RCA-43).

A tool that fails with `ToolError` or a connector error still produces evidence, with
`is_error` set and the reason as the output. The model can read it and try something else.

```bash
curl -s localhost:8000/incidents/$ID/investigations           # runs, newest first
curl -s localhost:8000/investigations/$RUN                    # with transcript and report
curl -s localhost:8000/investigations/$RUN/evidence           # E1, E2, ...
curl -s localhost:8000/investigations/$RUN/evidence/E2
```

## Investigator agent

Creating an incident queues the `investigate` job. The worker runs `rca.agent.runner.investigate`:

1. Make sure the context pack exists (RCA-38) and open a new `Investigation` row.
2. Send Claude a fixed system prompt (cached) plus a first message with the incident and its
   context pack.
3. Run the Anthropic SDK tool runner (`client.beta.messages.tool_runner`) with adaptive thinking
   and `effort`. Every tool goes through the evidence store, so each call becomes an `E<n>`.
4. Save the transcript and token usage after every turn. The run finishes `done` (the model
   stopped), `incomplete` (the iteration cap was hit) or `failed`.

The tools (`rca/agent/tools.py`). Time windows are given in minutes around the incident's start.
Releases default to the one that was running when the incident started.

| Tool | Source | What it returns |
|---|---|---|
| `search_logs` | Loki | log lines, oldest first (max 200) |
| `find_log_source` | code graph | the log statement and resolved traceback frames for a line |
| `query_metric` | Prometheus | per series: min/max/mean/last and at most 30 points |
| `service_health` | Prometheus | request rate, 5xx %, p99 |
| `k8s_events` | Kubernetes | events in the window, newest first (max 50) |
| `rollout_history` | Kubernetes | revisions with image tags and ConfigMaps |
| `code_search` | MCP server | semantic or by-name symbol search |
| `get_symbol` | MCP server | source of a symbol, or file lines, at a release |
| `graph_neighbors` | MCP server | callers or callees, up to 4 hops |
| `changes_between` | git + MCP server | commits (with files) and symbols changed between releases |
| `get_diff` | git | unified diff, for the service folder or one path (max 7,000 chars) |
| `blame` | git | the commit, author and subject of each line (max 80 lines) |

The code tools are clients of the MCP server (RCA-26). By default it runs in-process; set
`MCP_URL` (with `MCP_TOKEN`) to use a remote one. The git tools read the repo's local checkout
under `REPO_CACHE_DIR`. Refs and paths are validated, so `-`-prefixed refs and `..` paths are
refused. If a connector isn't configured, its tools return an error the model can read, and the
other tools keep working.

Credentials: run `ant auth login`, or set `ANTHROPIC_API_KEY`. If neither is present, the run
fails at once with `stop_reason=not_configured`, and the incident is marked failed. It does not
retry.

| Setting | Default |
|---|---|
| `AGENT_MODEL` | `claude-opus-5-5` |
| `AGENT_EFFORT` | `high` (`low` … `max`) |
| `AGENT_MAX_TOKENS` | `16000` per response |
| `AGENT_FALLBACKS` | `true` (server-side refusal fallback beta) |
| `ANTHROPIC_BASE_URL` | unset (only for a proxy) |

The tests replay scripted Claude responses through an `httpx` mock transport
(`tests/fake_claude.py`), so CI never calls the API.

## RCA report

When the agent stops investigating, it is asked for the report with structured output
(`output_config.format` set to the JSON schema of `RCAReport` in `rca/agent/report.py`). The
report has these parts:

- summary
- impact
- timeline
- root cause (commit, function, path and line)
- contributing factors
- ruled-out hypotheses
- confidence, with its reason
- remediation

Every claim lists the evidence ids it rests on. `check_citations` rejects a report when:

- a claim cites nothing;
- a claim cites an id the run never produced (`E99`), or something that isn't an id;
- the root cause names a commit or function that doesn't appear in the evidence it cites.

A rejected report goes back to the model with the list of problems, up to two times. If it is
still invalid after that, the run ends `incomplete` (`stop_reason=invalid_report`), and the last
report is stored with its problems. `GET /investigations/{id}` returns
`report = {report, valid, problems, revisions, text}`.

## Budgets, caching and refusals

Each investigation runs under four caps (`rca/agent/budget.py`):

| Setting | Default | Counts |
|---|---|---|
| `AGENT_MAX_SECONDS` | 900 | wall clock, checked after every model turn and every batch of tool calls |
| `AGENT_MAX_TOOL_CALLS` | 60 | tool calls (evidence items) |
| `AGENT_MAX_TOTAL_TOKENS` | 3,000,000 | input (cached included) plus output, summed over every request |
| `AGENT_MAX_COST_USD` | 5.0 | dollars at list prices |

Cost is computed per response, from the model that actually answered (a fallback can differ). It
uses list prices: for Opus 5.5, $4 input, $20 output, $5 cache write and $0.20 cache read per
million tokens. An unknown model is costed at the highest price, never as free. Cost is saved on
the investigation after every turn (`cost_usd`).

When a cap is reached, tool calls that were requested but not run get a "not run" result. The
model is then asked once for a **partial report** from the evidence it has. The run ends
`incomplete` with `stop_reason=budget:<cap>`. The report is stored with `partial: true` and a
budget summary. The same happens when the turn limit or `max_tokens` stops the loop.

Caching: the system prompt block carries a cache breakpoint, which covers the tools in front of
it. The request also sets top-level `cache_control`, so each turn reads the conversation so far
from the cache.

Refusals: with `AGENT_FALLBACKS`, a request a safety classifier declines is retried server-side
on a fallback model. If the run still ends with `stop_reason=refusal`, it is marked
`incomplete`, and no report is requested.

## Live progress (SSE)

`GET /incidents/{id}/events` streams the investigation's steps as Server-Sent Events. The event
types are `started`, `text` (the model's reasoning and hypotheses), `tool_call`, `evidence`
(with its `E<n>` id), `report`, `budget_exceeded` and `finished` (with status and cost).

```bash
curl -N localhost:8000/incidents/$ID/events
# id: 3
# event: tool_call
# data: {"seq": 3, "time": "...", "type": "tool_call", "tool": "search_logs", "input": {...}}
```

The worker publishes each event to Redis (`rca/events.py`). Each event gets a per-incident
sequence number (its SSE `id`). It is appended to a capped list (2,000 events, kept 7 days) and
published on a pub/sub channel.

A client gets the recorded events first, then the live ones. A reconnect sends `Last-Event-ID`
(or `?after=N`), so it resumes without duplicates. The stream ends after `finished`; use
`?follow=true` to keep it open for later runs. A keep-alive comment is sent every 15 seconds.
If publishing fails, the error is logged and the investigation carries on.

## Alerts (Alertmanager webhook)

`POST /webhooks/alertmanager` receives Alertmanager notifications (payload version 4). Every
firing alert needs a `service` label, which becomes the incident's service:

| What arrives | Result |
|---|---|
| a new alert (fingerprint + `startsAt` not seen before) | `created`: a new incident starting at `startsAt`, with its investigation queued at once |
| a new alert for a service with an open incident that started within `ALERT_MERGE_MINUTES` (30) | `merged` into that incident, no second investigation |
| the same alert again (group_interval, repeat_interval, retries) | `repeat`: the stored alert's notification count goes up, nothing else |
| that alert resolved | `resolved`: the end time is recorded on the alert |
| the alert firing again later (new `startsAt`) | a new outage, so a new incident if the old one is out of the merge window |

Alerts are stored in `incident_alerts`. A per-service advisory lock serialises concurrent
deliveries, so two of them can't both create an incident. Set `ALERTMANAGER_TOKEN` to require
`Authorization: Bearer <token>`; Alertmanager sends it through `http_config.authorization`.

The compose observability profile runs Prometheus with `deploy/prometheus/rules.yml`.
`ServiceErrorRateHigh` fires when more than 5% of a service's requests have returned 5xx for one
minute. Alertmanager (`deploy/alertmanager/alertmanager.yml`, port 9093) posts to
`http://host.docker.internal:8000/webhooks/alertmanager`, so run the API on port 8000.

## GitHub push webhook

`POST /webhooks/github` keeps the code graph current without polling. In the repo's GitHub
settings, add a webhook with content type `application/json`, the `push` event, and a secret.
Set the same value as `GITHUB_WEBHOOK_SECRET` on the API. If that variable is unset, the
endpoint answers 503 to everything.

- The `X-Hub-Signature-256` header must be `sha256=` + HMAC-SHA256(secret, raw body); otherwise the
  request gets 401. The comparison runs in constant time.
- A push to a registered repo's default branch, or of a tag matching its `release_pattern`
  (`shop-v*`), queues that repo's sync job (incremental reindex). Repos are matched by URL, in
  https, ssh or `git@` form.
- Each `X-GitHub-Delivery` id is acted on once: a redelivery gets `action: duplicate` and queues
  nothing. Delivery ids are kept in Redis for 7 days.
- `ping`, other events, other branches, deleted refs and unregistered repos are acknowledged with
  `action: ignored` and a reason.

## Web UI

Open `http://localhost:8000/ui`. The pages are server-rendered with Jinja (autoescaped) and use
htmx, which is vendored in `src/rca/ui/static`, so nothing loads from a CDN.

- **Incidents**: the list with a status filter. The table refreshes itself every 5 seconds.
- **Incident page**:
  - The **live trace**: each agent step as it happens (SSE from `/incidents/{id}/events`). Text
    is inserted with `textContent`, so nothing from a log line can run in the page.
  - The **investigation panel**: status, cost, the RCA report with its evidence ids as buttons,
    and the evidence list. Clicking an id shows that tool call's arguments and output. The panel
    reloads whenever an `evidence`, `report` or `finished` event arrives.
  - The context pack: top suspects with their commits, and the deploy timeline.
  - An **Investigate** button, with the same rules as `POST /incidents/{id}/investigate`.

## Reviewing a report

A finished investigation's report starts as a **draft**. Reviewers judge each hypothesis (the
root cause, each contributing factor, each "ruled out"), then move the report along:

```
draft ──(every hypothesis has a verdict)──▶ reviewed ──▶ published
  ▲                                            │            │
  └──────────────── reopen, with a note ◀──────┴────────────┘
```

| Call | Who | What |
|---|---|---|
| `GET /investigations/{id}/review` | anyone | status, each hypothesis with its verdict, full history |
| `PUT /investigations/{id}/review/hypotheses/{key}` `{"verdict": "accepted"\|"rejected", "note": "..."}` | reviewer | only while draft; `key` is `root_cause`, `contributing_factors[0]`, `ruled_out[1]`... |
| `POST /investigations/{id}/review/status` `{"to": "reviewed", "expected": "draft"}` | reviewer | 409 if the move isn't allowed, or the status is no longer `expected` |

Every verdict and status change is appended to `review_events`: who, when, from what, to what, and the
note. Nothing is overwritten. Verdicts on reviewed reports are the feedback the evals use
(`rca.db.reviews.feedback`).

**Who is a reviewer.** Callers send `Authorization: Bearer <token>`. `API_USERS` lists each user with a
role (`viewer` < `reviewer` < `admin`) and the token's SHA-256 only. To make one:

```bash
uv run python -m rca.auth new-token alice reviewer
# prints the token (give it to alice) and the API_USERS entry to add, e.g.
# API_USERS='[{"name": "alice", "role": "reviewer", "token_sha256": "..."}]'
```

The incident page shows the review status, the verdicts and the history. Reviewers signed in to the UI
also get the verdict forms and the status buttons there.

## Sign-in and roles

Two ways in, both giving a user one of three roles:

- **Bearer tokens** (`API_USERS`, above) for scripts and CI.
- **OIDC single sign-on** for people using the UI: any OpenID Connect provider (Okta, Google, Keycloak,
  Dex, ...). The role comes from the ID token's groups claim.

| Role | May |
|---|---|
| viewer | read everything: incidents, reports, the code graph |
| reviewer | + start investigations, record verdicts, change review status, publish |
| admin | + repos, reindexing, runtime settings |

Webhooks (`/webhooks/*`) are not behind the sign-in; they check their own signature or secret. `/health`
and `/metrics` stay open for probes and Prometheus.

```bash
AUTH_REQUIRED=true                     # nothing is readable without a user (default: reads are open)
OIDC_ISSUER=https://sso.example.com    # discovery: $OIDC_ISSUER/.well-known/openid-configuration
OIDC_CLIENT_ID=rca
OIDC_CLIENT_SECRET=...                 # from the environment or a secret store, never a file in git
OIDC_GROUPS_CLAIM=groups
OIDC_REVIEWER_GROUPS='["sre"]'
OIDC_ADMIN_GROUPS='["platform"]'       # anyone else who signs in is a viewer
SESSION_SECRET=$(openssl rand -hex 32) # signs the session cookie
PUBLIC_BASE_URL=https://rca.example.com
```

Register `$PUBLIC_BASE_URL/auth/callback` as the redirect URI. The flow is authorization code with PKCE;
the session is a signed cookie (`rca_session`, HttpOnly, SameSite=Lax, `SESSION_MAX_AGE_S`, 8 h by
default). `/auth/login?next=/ui/...` returns to the page after sign-in (only paths on this site);
`/auth/logout` clears the session and `/auth/me` shows who you are. With `AUTH_REQUIRED` unset, reads stay
open and writes still need a reviewer or admin.

To try it locally, run [Dex](https://dexidp.io) with its `mockCallback` connector (it signs everyone in as
a test user in the group `authors`) and set `OIDC_REVIEWER_GROUPS='["authors"]'`.

## Publishing a report

When a report becomes **published**, the worker sends it to the targets that are configured:

- **GitHub issue**, one per incident, labelled `rca-report`. It contains the report as markdown,
  the review verdicts, the evidence list, and a link back to the incident page. Publishing again
  updates the same issue and adds a comment. That happens after a reopen, or when a newer
  investigation of the incident is published. The issue is never duplicated: its number is kept in
  `publications`, and if a run died before saving it, the issue is found again by a hidden
  marker.
- **Slack** (optional): a short message with the root cause and links, on each publish.

```bash
PUBLISH_GITHUB_REPO=owner/incidents
PUBLISH_GITHUB_TOKEN=...      # fine-grained token, Issues: read and write; separate from the read-only GITHUB_TOKEN
SLACK_WEBHOOK_URL=...         # an incoming-webhook URL
PUBLIC_BASE_URL=https://rca.example.com   # for the links back to the UI
```

A failed send is shown in `GET /investigations/{id}/review` (`publications[].last_error`).
`POST /investigations/{id}/review/publish` (reviewer) tries again. The report is model-written
text, so the markdown escapes HTML, `|` and newlines in tables, and disarms `@mentions`.

## Evals

An eval case is a recorded incident: the incident, its context pack, every tool response the
investigation got, and the real root cause (`evals/cases/*.json`). Running a case replays those
responses, so no live system is touched (no Loki, Prometheus, Kubernetes, git or code graph). The
real agent loop runs on them, and the report is scored.

```bash
uv run python -m rca.evals                           # every case, heuristic baseline: free, deterministic
uv run python -m rca.evals --model claude-opus-5-5   # the real agent (costs money; ant auth login or ANTHROPIC_API_KEY)
uv run python -m rca.evals --case v2-timeout-key-rename --json scores.json
```

```
case                          model      status  root cause  commit  function  citations  tools  misses
card-mask-index-error         heuristic  done          0.50     yes        NO      valid      5       0
decline-rate-config           heuristic  done          1.00     yes         –      valid      5       0
payment-config-table-renamed  heuristic  done          0.00      NO         –      valid      9       0
v2-timeout-key-rename         heuristic  done          1.00     yes       yes      valid      8       0
...
MEAN                                                   0.60                        10/10    6.5       0
```

What each column means:

- **root cause**: the share of the expected answer found (commit and function).
- **citations**: whether the report passed the evidence check.
- **misses**: tool calls with no recorded response. The model gets an error for these. Many misses mean the case should be recorded again with more calls.

Runs use a separate database, `<db>_evals`, which is recreated on every run.

The **heuristic** model is a scripted stand-in for the model:

1. errors;
2. where the first error comes from;
3. blame on the failing line;
4. the commit.

It is the baseline to beat. It cannot see bugs that aren't code changes.

**The cases.** There are ten, each a bug release of the sample shop (`shop-v2`, `shop-v3` ... `shop-v11`):

| case | release | bug | what makes it hard |
|---|---|---|---|
| v2-timeout-key-rename | shop-v2 | code reads a renamed config key | a config change just before is a red herring |
| gateway-confirm-timeout | shop-v3 | a confirmation poll that always times out | – |
| receipts-memory-leak | shop-v4 | ~3 MB kept per order | no error logged; pods get OOM-killed |
| decline-rate-config | shop-v5 | decline rate 0.1 → 0.7 in config | config only; declines are warnings |
| warehouse-n-plus-one | shop-v6 | one warehouse call per unit | latency, not errors |
| gateway-v2-upstream-500 | shop-v7 | charges moved to an endpoint that answers 500 | the traceback ends in `call_gateway`, but the change is in `charge_card` |
| reservation-slot-off-by-one | shop-v8 | IndexError for 3-unit orders | 500s with no ERROR line |
| card-mask-index-error | shop-v9 | card masking assumes dashes | every checkout 500s, with no ERROR line |
| currency-digits-type-error | shop-v10 | `round()` with a string | 500s with no ERROR line |
| payment-config-table-renamed | shop-v11 | config table renamed | the traceback points at unchanged code |

Each bug is a commit on top of `shop-v1`, tagged and never merged. They were staged on the kind
cluster a few minutes apart: deploy, traffic, an incident, then `record`. So a window wider than
about two minutes after an incident's start shows the next incident's logs too.

**The regression gate.** `evals/baseline.json` holds the baseline's scores. CI runs
`uv run python -m rca.evals --check`. It fails if any case's root-cause score drops, its citations
stop being valid, or it stops finishing, and it writes the delta table to the run's summary. When
a change is meant to move the scores, run `--write-baseline` and commit the result.

The heuristic doesn't read the prompt, so a **prompt change** only shows up in the Claude run. CI does that run when the repository has an `ANTHROPIC_API_KEY` secret (it costs money): it reports the
delta against the baseline, and gates on `evals/baseline-claude.json` once that file is committed.
To check the gate itself, run `AGENT_MAX_TOOL_CALLS=2 uv run python -m rca.evals --check`, which
fails on every case.

**Recording a case** from a live incident. It either probes the live systems with the heuristic, or exports the calls of an existing investigation with `--investigation ID`:

```bash
uv run python -m rca.evals record INCIDENT_ID --name v2-timeout-key-rename \
    --expect-commit f590dc1c34b7 --expect-function samples/shop/app.py::charge_card
```

Recorded outputs are the redacted ones the model saw. Check a case before committing it.

## Traces and metrics

**Traces** (OpenTelemetry), exported over OTLP/HTTP when `OTEL_EXPORTER_OTLP_ENDPOINT` is set.
Compose's observability profile runs Jaeger for them:

```bash
docker compose -f deploy/docker-compose.yml --profile observability up -d jaeger
export OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318   # for the API, the worker and rca.evals
# UI: http://localhost:16686 (services rca-api, rca-worker, rca-evals)
```

An investigation is one trace:

- an `investigation` span, with the incident, investigation id, status, stop reason, turns and cost;
- under it, an `llm.turn` span per model call. It holds `gen_ai.usage.*` tokens, the cost, and the finish reason. Report requests are numbered -1, -2 and so on;
- a `tool <name>` span per tool call, with its evidence id, output size, and error flag.

Each HTTP request is a server span, from FastAPI's own telemetry. It continues a caller's
`traceparent` and carries the `rca.request_id` that the log lines also have. Spans hold ids,
names, counts and costs, never log lines or tool output.

**Metrics** (Prometheus). The API serves them at `GET /metrics`. Investigations run in the worker,
which serves them on `:9101` (`WORKER_METRICS_PORT`). Compose's Prometheus scrapes both.

| metric | labels | what |
|---|---|---|
| `rca_http_requests_total`, `rca_http_request_seconds` | method, route (template), status | API requests |
| `rca_investigations_total` | status (done, incomplete, failed, crashed) | finished investigations |
| `rca_investigation_seconds`, `rca_investigation_cost_usd` | | per investigation |
| `rca_llm_cost_usd_total`, `rca_llm_tokens_total` | kind (input, output, cache reads and writes) | model spend |
| `rca_tool_calls_total`, `rca_tool_call_seconds` | tool, outcome (ok, error) | tool calls and errors |

## Deploying (container image and Helm chart)

**Image.** `Dockerfile` is multi-stage: uv installs the locked dependencies and the project into
`/app/.venv` in a build stage; the runtime stage has no compilers and no uv, only the venv, `git`,
`tini` and the code parser (`code-review-graph`, in `/opt/parser`). It runs as uid 10001 with a
read-only root filesystem; writable paths are `/data` (checkouts, parser data, models), `/app/logs`
and `/tmp`. One image serves both processes:

```bash
docker build -t rca-agent:dev .
# API (default command): uvicorn rca.api.app:app on :8000
# worker:                arq rca.worker.WorkerSettings
```

**Chart** (`deploy/helm/rca-agent`):

| Object | What |
|---|---|
| `api` Deployment + Service | init container runs `alembic upgrade head`; probes below |
| `worker` Deployment + PVC | same migration init container; `/data` on a ReadWriteOnce volume, so `Recreate` |
| Postgres, Redis, Neo4j StatefulSets | bundled; disable each with `<store>.enabled=false` and set its URL in `secrets` |
| `<release>-secrets` Secret | `secrets:` values (or bring your own: `existingSecret`) |
| `<release>-internal` Secret | the stores' passwords, generated once, kept on upgrade and uninstall |
| ServiceAccount + Role in `watch.namespace` | read-only: pods, events, configmaps, deployments, replicasets |
| NetworkPolicies | app pods: in on 8000/9101 only; out to DNS, the stores, the Kubernetes API and `networkPolicy.egress` (default: HTTPS to public addresses). Stores: in from the app pods only, out to nothing |

Probes: `GET /healthz` (liveness: the process answers, nothing else) and `GET /readyz` (readiness:
Postgres, Redis and Neo4j each answer within 2 s; a `503` names the one that didn't). The worker's
liveness is `python -m rca.worker_alive`: is the health key the worker refreshes every 60 s still there
(like `arq --check`, without importing the whole app on every probe).
Migrations take a Postgres advisory lock, so every pod can run them at once.

```bash
helm upgrade --install rca-agent deploy/helm/rca-agent -n rca --create-namespace \
  --set watch.namespace=shop --set existingSecret=rca-agent-secrets \
  --set config.LOKI_URL=http://loki.monitoring:3100 \
  --set-json 'networkPolicy.egress=[{"cidr":"0.0.0.0/0","except":["10.0.0.0/8","172.16.0.0/12","192.168.0.0/16"],"ports":[443]},{"cidr":"10.0.40.0/24","ports":[3100,9090]}]'
```

**On kind**, next to the sample shop (after `deploy/k8s/up.sh` and with the compose observability
profile running):

```bash
deploy/helm/kind-install.sh
kubectl -n rca port-forward svc/rca-agent-api 8010:8000   # http://127.0.0.1:8010/ui/incidents
```

It builds and loads the image, installs with `deploy/helm/kind-values.yaml` (`AGENT_MODEL=heuristic`:
the free scripted model, so no API key and no cost; `EMBEDDINGS=hash`), creates an admin token in
`.cache/kind/admin-token`, allows egress to the host's Loki, Prometheus and Jaeger, copies a mirror
of this repo onto the worker's volume and registers it as the shop's repo (`file://`, so `ENV=dev`).
For Claude instead, set `config.AGENT_MODEL=claude-opus-5-5` and `secrets.ANTHROPIC_API_KEY`.

Give Docker at least 8 GB of memory for this: the chart (about 2 GB with Neo4j) runs next to the
compose stack and the shop. With 4 GB the VM swaps, probes time out and pods restart. Scale it down
when you're done: `kubectl -n rca scale deploy,sts --all --replicas=0` (the install script scales it
back up).

## Git history

When a release is indexed, its **previous release** is the nearest ancestor commit that is
already indexed. The commits between the two (`git log prev..release -- <subdir>`, no merges, at
most 200; a repo's first release keeps its last 50) become `Commit` nodes the release
`INCLUDES`. Each commit's diff hunks (`git show -U0`) give the lines it touched; lines that later
commits in the range moved are carried forward through `git diff <commit> <release>`, then
intersected with the release's symbols: the innermost function, class or test containing a
touched line gets `(symbol)-[:MODIFIED_BY {release, lines}]->(commit)`. Changes outside any
symbol (imports, module code) are attributed to the file. In the sample, shop-v2 includes one
commit, and it modified exactly `charge_card` (line 79).

```cypher
MATCH (r:Release)-[:INCLUDES]->(c:Commit)<-[e:MODIFIED_BY]-(s:Symbol)
WHERE 'shop-v2' IN r.refs AND e.release = r.sha
RETURN c.message, s.qualname, e.lines
```

## MCP server

The same queries as MCP tools, so Claude Code (or any MCP client) can explore the graph:
`list_repos`, `find_symbol`, `callers`, `callees`, `path`, `flows`, `impact`, `changes`,
`read_source`, `search_code`. Repos are named (`shop`), all tools are read-only, and limits
match the HTTP API.

```bash
MCP_TOKEN=$(openssl rand -hex 24) uv run python -m rca.mcp_server   # http://127.0.0.1:8090/mcp
claude mcp add --transport http rca http://127.0.0.1:8090/mcp --header "Authorization: Bearer $MCP_TOKEN"
claude -p "What calls charge_card in repo shop?"
# place_order (samples/shop/app.py:91) is the only caller
```

Requests without the token get `401`. Every tool call is appended to `logs/mcp-audit.jsonl`
(time, tool, client = a hash of the token, arguments, ok/error, ms) and logged as `mcp tool call`.

## Sample logs

`logs/app.log` is a committed fixture: 50 minutes of normal traffic, then a database-timeout
incident starting at 14:32 with one traceback. The tests depend on it, so regenerate it only
with the exact fixture command:

```bash
uv run python scripts/gen_logs.py --seed 42 --start 2026-12-07T14:00:00
```

For other logs, write elsewhere: `--out logs/other.log` (or `--out -` for stdout).
See `--help` for `--lines`, `--minutes`, and `--incident-at`.

## Tests

```bash
uv run pytest -v
```

The tests cover `/health`, `/logs/search`, `/rca`, the settings, request-ID logging, and the
database. They build the app with their own `Settings` (fake key, no `.env`) and replace
`llm.complete` with a fake, so they need no network or API key and run in under a second.

Database tests need Postgres running (`docker compose -f deploy/docker-compose.yml up -d`). They
never use your dev database: each run drops and recreates a test database, `<dev db>_test`
(`rca_test`), and builds it with the real Alembic migrations, so a broken migration fails the
tests. Each test runs in a transaction that is rolled back. Set `TEST_DATABASE_URL` to use another
server; its database name must end in `_test`, because it is dropped on every run. Without
Postgres, database tests are skipped with a message saying what to run (`pytest -rs` shows why).
