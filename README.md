# Log RCA Agent

When a service starts failing, this agent works out why. An alert opens an incident. An agent
(Claude, through the Anthropic API) then investigates the service's logs, metrics, Kubernetes state,
code and git history. It writes a root-cause report in which every claim cites the evidence it came
from. A person reviews the report, accepts or rejects each hypothesis, and publishes it to a GitHub
issue and Slack.

```
alert ──▶ incident ──▶ context pack ──▶ agent + tools ──▶ cited report ──▶ review ──▶ GitHub / Slack
           (Postgres)   (deploys, suspects,   (logs, metrics, k8s,              (UI or API)
                         first errors)         code graph, git)
```

The agent only reads. Every tool is read-only, and its output is redacted before the model sees it.
Each investigation runs under hard limits on time, tool calls, tokens and money. A report whose
citations don't check out is sent back for revision, never shown as if it were valid.

**Contents:** [Quick start](#quick-start) · [How it works](#how-it-works) · [Setup](#setup) ·
[Configuration](#configuration-reference) · [Deploying](#deploying) · [Operating](#operating) ·
[Development](#development) · [More docs](#more-docs)

## Quick start

You need Docker (8 GB of memory for everything at once), [uv](https://docs.astral.sh/uv/), git and
Python 3.12. The demo uses a free scripted model, so it needs no API key.

```bash
git clone <this repo> && cd <it>
uv sync
uv tool install code-review-graph==2.4.0          # the code parser the worker runs
echo 'OPENROUTER_API_KEY=not-used' > .env          # required setting; only the old /rca endpoint uses it
deploy/shop/build.sh                               # the sample shop's images, one per release tag
docker compose -f deploy/docker-compose.yml --profile observability up -d
scripts/demo.sh --keep
```

`scripts/demo.sh` runs a whole incident in about 8 minutes:

1. It deploys shop v1, then v2, whose checkout reads a config key that was renamed.
2. Prometheus raises the alert and Alertmanager posts it to the agent.
3. The agent investigates and its report is checked.
4. The report is reviewed and published to a local GitHub/Slack stand-in.

With `--keep`, the UI stays up at http://127.0.0.1:8000/ui/incidents. A recorded run is in
[docs/demo-run.txt](docs/demo-run.txt).

## How it works

```mermaid
flowchart LR
    am([Alertmanager]) -- webhook --> api
    gh([GitHub push]) -- webhook --> api
    people([Reviewers]) -- "UI / API<br/>(OIDC or token)" --> api

    subgraph app["Log RCA Agent"]
        api["API<br/>FastAPI: REST, webhooks,<br/>UI, live progress (SSE)"]
        worker["Worker (arq)<br/>investigations · repo sync<br/>context packs · publishing"]
        agent["Agent<br/>Claude + 12 read-only tools"]
        worker --> agent
    end

    api -- jobs --> redis[("Redis<br/>queue, events")]
    redis --> worker
    api & worker --> pg[("Postgres<br/>incidents, runs, evidence,<br/>reviews, repos, deploys")]
    api & worker --> neo[("Neo4j<br/>code graph per release")]

    agent -- LogQL --> loki[(Loki)]
    agent -- PromQL --> prom[(Prometheus)]
    agent -- read-only SA --> k8s[(Kubernetes)]
    agent -- checkout --> git[(git repos)]
    agent -- Messages API --> claude{{Claude}}
    worker -- issues --> ghi([GitHub Issues])
    worker -- webhook --> slack([Slack])
```

**Before any incident**, you register a service's git repo. The worker clones it and parses every
release tag into a code graph in Neo4j: functions, calls, routes, cross-service links, the log
statements each function emits, and what each commit changed. CI records deployments, and the push
webhook keeps the graph current.

**When an alert fires**, the API opens an incident. Related alerts are merged into it, and repeats are
ignored. The worker first builds a **context pack** from what is cheap to know: the release that was
live, what changed since the last one, the first error lines, and the functions that emit them. Then
it runs the **agent**. Claude gets the context pack and twelve tools:

| Tool | Reads |
|---|---|
| `search_logs`, `find_log_source` | Loki; a log line mapped back to the function that wrote it (and the traceback's culprit) |
| `query_metric`, `service_health` | Prometheus: any PromQL, or rate / errors / p99 for a service |
| `rollout_history`, `k8s_events` | Kubernetes: ReplicaSets with images and change causes; warnings |
| `code_search`, `get_symbol`, `graph_neighbors` | the code graph at the live release: semantic or name search, source, callers and callees |
| `changes_between`, `get_diff`, `blame` | git: commits between releases with the functions they touched, diffs, line history |

Every tool result is stored as numbered evidence (`E1`, `E2`, ...). Secrets are redacted before
storage. The report is structured: a summary, the impact, a timeline, the root cause (commit,
function, line), contributing factors, what was ruled out, a confidence level and remediation. Every
claim in it lists the evidence ids it rests on, and ids that don't exist get the report sent back.
Budgets cap each run (15 minutes, 60 tool calls, 3 M tokens, $5 by default). Hitting one ends the
run `incomplete`, with a partial report written from the evidence gathered so far.

**Afterwards**, a reviewer accepts or rejects each hypothesis and marks the report reviewed, then
published. Publishing creates or updates one GitHub issue per incident and posts to Slack. Verdicts
are kept as feedback for the evals: recorded incidents replayed against prompt changes in CI.

The incident page in the UI streams the investigation live. It shows each tool call as it happens,
then the report with every citation linked to its evidence. Traces (OpenTelemetry) and Prometheus
metrics cover requests, investigations, tool calls, tokens and cost.

## Setup

### 1. Install and start the services

```bash
uv sync                                            # Python 3.12 deps into .venv
uv tool install code-review-graph==2.4.0          # the parser (a separate tool; pinned)
docker compose -f deploy/docker-compose.yml up -d  # Postgres (pgvector), Redis, Neo4j
docker compose -f deploy/docker-compose.yml --profile observability up -d   # + Loki, Alloy, Prometheus,
                                                   #   Alertmanager, Grafana, Jaeger and the sample shop
uv run alembic upgrade head                        # create / update the tables
```

All ports bind to localhost. Default logins are in [docs/guide.md](docs/guide.md#local-services-postgres-redis-neo4j).

### 2. Configure

Settings are environment variables, or lines in `.env` (gitignored; environment variables win).
The [configuration reference](#configuration-reference) lists every setting. The minimum:

```bash
OPENROUTER_API_KEY=...      # required by the settings; only the original POST /rca endpoint uses it
# the agent's model: Claude. Sign in once with `ant auth login`, or set ANTHROPIC_API_KEY.
# AGENT_MODEL=heuristic runs the free scripted model instead (demos, no credentials)
LOKI_URL=http://127.0.0.1:3100
PROMETHEUS_URL=http://127.0.0.1:9090
```

Make a token for yourself. Changes need a reviewer or admin, and repos need an admin:

```bash
uv run python -m rca.auth new-token alice admin    # prints the token and the API_USERS entry
export API_USERS='[{"name": "alice", "role": "admin", "token_sha256": "..."}]'
```

For people using the UI, configure OIDC single sign-on instead (`OIDC_*`, below).

### 3. Run

```bash
uv run fastapi run src/rca/api/app.py --port 8000  # API + UI: http://127.0.0.1:8000/ui/incidents
uv run arq rca.worker.WorkerSettings               # worker (second terminal)
```

API docs are at http://127.0.0.1:8000/docs. Probes: `GET /healthz` (the process is up) and
`GET /readyz` (Postgres, Redis and Neo4j answer).

### 4. Point it at a service

```bash
T="Authorization: Bearer $TOKEN"; J='content-type: application/json'
# the code: a git URL (https://, ssh://, git@, file://; local paths in dev only)
curl -X POST localhost:8000/repos -H "$T" -H "$J" \
  -d '{"name": "shop", "url": "https://github.com/acme/shop.git", "release_pattern": "v*"}'
curl -H "$T" localhost:8000/repos                  # wait for sync_status: ready
curl -X POST localhost:8000/services -H "$T" -H "$J" -d '{"name": "shop", "repo": "shop"}'
# from CI/CD after every rollout
curl -X POST localhost:8000/deployments -H "$T" -H "$J" \
  -d '{"service": "shop", "env": "prod", "ref": "v2.3.0", "deployed_at": "2026-12-11T09:00:00Z"}'
```

Logs must reach Loki with a `service` label, and metrics Prometheus with the same label
(`http_requests_total{service, status}` drives `service_health`). For the alert, add a rule with a
`service` label (see `deploy/prometheus/rules.yml`). Then point an Alertmanager receiver at
`POST /webhooks/alertmanager`, with `ALERTMANAGER_TOKEN` as its bearer token. To keep the graph
current on every push, add a GitHub webhook to `POST /webhooks/github` with `GITHUB_WEBHOOK_SECRET`.
Private repos take a token: set `RCA_GIT_TOKEN_<NAME>` and register the repo with `"auth_ref": "<NAME>"`.

You can also open an incident by hand: `POST /incidents`, then `POST /incidents/{id}/investigate`.

## Configuration reference

Every setting is an environment variable (case-insensitive) or a line in `.env`. A missing or
invalid one stops the process at startup with a message naming it. Secret values are held as
`SecretStr`: they print as `**********` and are never logged.

**Core**

| Variable | Default | Meaning |
|---|---|---|
| `ENV` | `dev` | `dev`, `test` or `prod`. `prod` refuses local-path repos |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`. Logs are JSON lines on stdout |
| `DATABASE_URL` | `postgresql+asyncpg://rca:rca@127.0.0.1:5432/rca` | Postgres (secret: holds the password) |
| `REDIS_URL` | `redis://127.0.0.1:6379/0` | job queue and live events (secret) |
| `NEO4J_URL` | `bolt://127.0.0.1:7687` | the code graph |
| `NEO4J_USER` / `NEO4J_PASSWORD` | `neo4j` / `rca-dev-password` | Neo4j login (password is secret) |
| `PUBLIC_BASE_URL` | `http://localhost:8000` | this service's address, for links in published reports and the sign-in callback |

**The agent**

| Variable | Default | Meaning |
|---|---|---|
| `AGENT_MODEL` | `claude-opus-5-5` | the model; `heuristic` = the free scripted model from the evals |
| `ANTHROPIC_API_KEY` | | Claude API key (secret). Unset: the SDK's own lookup (`ant auth login` profile, `ANTHROPIC_AUTH_TOKEN`) |
| `ANTHROPIC_BASE_URL` | | a different API endpoint (a proxy or gateway) |
| `AGENT_EFFORT` | `high` | `low` ... `max`: how hard the model thinks per turn |
| `AGENT_MAX_TOKENS` | `16000` | output tokens per response |
| `AGENT_FALLBACKS` | `true` | if a safety classifier declines a request, retry it on a fallback model |
| `AGENT_MAX_SECONDS` | `900` | budget: wall clock per investigation |
| `AGENT_MAX_TOOL_CALLS` | `60` | budget: tool calls per investigation |
| `AGENT_MAX_TOTAL_TOKENS` | `3000000` | budget: input + output tokens per investigation |
| `AGENT_MAX_COST_USD` | `5.0` | budget: dollars per investigation, at list prices |
| `REDACT_PATTERNS` | `[]` | extra regexes (JSON list) whose matches are masked in evidence, on top of the built-in ones |

**Connectors** (all read-only)

| Variable | Default | Meaning |
|---|---|---|
| `LOKI_URL` | `http://127.0.0.1:3100` | logs |
| `LOKI_TIMEOUT_S` / `LOKI_MAX_WINDOW_MINUTES` / `LOKI_MAX_LINES` | `10` / `360` / `5000` | per-query limits |
| `PROMETHEUS_URL` | `http://127.0.0.1:9090` | metrics |
| `PROMETHEUS_TIMEOUT_S` / `PROMETHEUS_MAX_WINDOW_MINUTES` | `10` / `1440` | per-query limits |
| `K8S_API_URL`, `K8S_TOKEN_FILE`, `K8S_CA_FILE` | | API server and a ServiceAccount's token and CA. Unset inside a cluster: the pod's own ServiceAccount |
| `K8S_NAMESPACE` | `default` | the namespace the agent reads |
| `K8S_TIMEOUT_S` | `10` | per request |
| `GITHUB_TOKEN` | | read-only token (contents, pull requests) for the GitHub connector (secret) |
| `GITHUB_API_URL` / `GITHUB_TIMEOUT_S` | `https://api.github.com` / `15` | GitHub Enterprise or a stand-in |

**Code and repos**

| Variable | Default | Meaning |
|---|---|---|
| `REPO_CACHE_DIR` | `.cache/repos` | where the worker keeps checkouts |
| `GRAPH_CACHE_DIR` | `.cache/graphs` | the parser's working data |
| `PARSER_BIN` | `code-review-graph` | the parser executable |
| `OVERLAY_FILE` | `overlay.yaml` | curated cross-service links (see `overlay.example.yaml`); optional |
| `EMBEDDINGS` | `fastembed` | semantic code search: `fastembed` (local model, downloaded once), `hash` (no model), `off` |
| `EMBEDDING_MODEL` | `BAAI/bge-small-en-v1.5` | the fastembed model |
| `RCA_GIT_TOKEN_<NAME>` | | a token for private repos registered with `"auth_ref": "<NAME>"` |
| `MCP_URL` | | the agent's code tools use this MCP server; unset: an in-process one |
| `MCP_TOKEN` / `MCP_HOST` / `MCP_PORT` | / `127.0.0.1` / `8090` | the standalone MCP server (`python -m rca.mcp_server`); it refuses to start without a token |

**Alerts, webhooks and publishing**

| Variable | Default | Meaning |
|---|---|---|
| `ALERTMANAGER_TOKEN` | | bearer token Alertmanager must send; unset: the webhook is open (localhost only!) |
| `ALERT_MERGE_MINUTES` | `30` | an alert for a service with an open incident that started this recently joins it |
| `GITHUB_WEBHOOK_SECRET` | | HMAC secret of the push webhook; unset: the webhook refuses everything |
| `PUBLISH_GITHUB_REPO` | | `owner/name` that gets one issue per published incident |
| `PUBLISH_GITHUB_TOKEN` | | token that may write issues there (secret; separate from `GITHUB_TOKEN`) |
| `SLACK_WEBHOOK_URL` | | Slack incoming webhook for published reports (secret) |

**Sign-in**

| Variable | Default | Meaning |
|---|---|---|
| `API_USERS` | `[]` | bearer-token users: JSON list of `{name, role, token_sha256}` (`python -m rca.auth new-token`) |
| `AUTH_REQUIRED` | `false` | `true`: reading needs a signed-in viewer too (writes always need a reviewer or admin) |
| `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` | | single sign-on with any OpenID Connect provider (the secret is secret) |
| `OIDC_SCOPES` | `openid email profile groups` | scopes requested |
| `OIDC_GROUPS_CLAIM` | `groups` | the ID-token claim listing the user's groups |
| `OIDC_ADMIN_GROUPS` / `OIDC_REVIEWER_GROUPS` | `[]` / `[]` | groups (JSON lists) that make an admin / a reviewer; anyone else is a viewer |
| `SESSION_SECRET` | | signs the session cookie; required with OIDC (`openssl rand -hex 32`) |
| `SESSION_MAX_AGE_S` | `28800` | how long a sign-in lasts |

**Telemetry**

| Variable | Default | Meaning |
|---|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | | OTLP/HTTP endpoint for traces (e.g. Jaeger `http://127.0.0.1:4318`); unset: no tracing |
| `WORKER_METRICS_PORT` | `9101` | the worker's Prometheus `/metrics`; the API serves `/metrics` itself |

**The original log-window endpoint** (`POST /rca`, kept from the first version)

| Variable | Default | Meaning |
|---|---|---|
| `OPENROUTER_API_KEY` | required | OpenRouter key (secret); any value if you don't use `/rca` |
| `LLM_MODEL` | `openrouter/free` | its model |
| `LOG_FILE` | `logs/app.log` | the file it reads |

## Deploying

One container image serves both processes. The Helm chart in `deploy/helm/rca-agent` runs the API,
the worker, and Postgres, Redis and Neo4j as StatefulSets. It sets up read-only RBAC in the namespace
being investigated, NetworkPolicies with an egress allowlist, and liveness/readiness probes.

```mermaid
flowchart LR
    users([Reviewers, Alertmanager,<br/>GitHub webhooks]) -- ":8000<br/>(apiIngressFrom)" --> apisvc

    subgraph rca["namespace: rca (Helm release)"]
        apisvc["Service: api"] --> api["Deployment: api<br/>uvicorn · /healthz /readyz<br/>init: alembic migrate"]
        worker["Deployment: worker (1 replica)<br/>arq · liveness: rca.worker_alive<br/>init: alembic migrate"]
        pvc[("PVC 10Gi<br/>repos, graphs, models")]
        worker --- pvc
        subgraph data["StatefulSets (only api + worker may connect)"]
            pg[("Postgres + pgvector<br/>:5432 · 5Gi")]
            redis[("Redis<br/>:6379 · 1Gi")]
            neo[("Neo4j<br/>:7687 · 5Gi")]
        end
        api & worker --> pg & redis & neo
        secrets["Secrets: existingSecret<br/>+ RELEASE-internal (generated)"] -.-> api & worker
    end

    subgraph watched["namespace: watch.namespace"]
        role["Role (read-only): pods, events,<br/>configmaps, deployments, replicasets"]
    end

    worker -- "kube API<br/>(ServiceAccount)" --> role
    worker -- "egress allowlist<br/>(networkPolicy.egress)" --> ext[(Loki · Prometheus · OTLP<br/>Claude API · GitHub · Slack)]
    prom([Prometheus]) -- ":9101 metrics" --> worker
```

The API and worker can reach only DNS, the three bundled stores, the Kubernetes API and the
addresses listed in `networkPolicy.egress`; the stores accept connections only from the API and
worker and make none of their own.

```bash
docker build -t registry.example.com/rca-agent:0.1.0 . && docker push registry.example.com/rca-agent:0.1.0
helm upgrade --install rca-agent deploy/helm/rca-agent -n rca --create-namespace \
  --set image.repository=registry.example.com/rca-agent --set image.tag=0.1.0 \
  --set watch.namespace=shop --set existingSecret=rca-agent-secrets \
  --set config.LOKI_URL=http://loki.monitoring:3100 --set config.PROMETHEUS_URL=http://prometheus.monitoring:9090
```

Put secret settings in the Secret named by `existingSecret`, using the same keys as the variables
above. Add the addresses of Loki, Prometheus and your OTLP collector to `networkPolicy.egress`. To
try the chart on a local kind cluster next to the sample shop, run `deploy/helm/kind-install.sh`.
Details: [docs/guide.md](docs/guide.md#deploying-container-image-and-helm-chart).

## Operating

[docs/runbook.md](docs/runbook.md) covers what to check and what to do when:

- a connector is down (Loki, Prometheus, Kubernetes, GitHub, Neo4j, Postgres, Redis);
- an investigation hits its budget, fails or hangs;
- a repo won't sync or index;
- alerts don't open incidents, or reports don't publish;
- sign-in fails.

Metrics to watch: `rca_investigations_total{status}`, `rca_investigation_cost_usd`,
`rca_tool_calls_total{tool, outcome="error"}`, `rca_llm_cost_usd_total` and
`rca_http_requests_total{status=~"5.."}`.

## Development

```bash
uv run pytest                     # needs the compose services; tests that need one that's down are skipped
uv run ruff check . && uv run mypy src
uv run python -m rca.evals        # replay the recorded incidents with the scripted model; --check gates on the baseline
```

CI runs all of these plus a Helm lint, and the eval regression gate. With an `ANTHROPIC_API_KEY`
secret, it also scores Claude on the recorded incidents, so a prompt change shows its effect.
The code map is in [docs/guide.md](docs/guide.md#code-layout-and-the-first-endpoint-post-rca).

## More docs

- [docs/guide.md](docs/guide.md): every subsystem in detail. Covers the code graph, connectors,
  correlation, the agent and its report, review, publishing, sign-in, evals, telemetry and deployment.
- [docs/runbook.md](docs/runbook.md): operating it.
- [docs/adr/](docs/adr/): architecture decisions.
- [samples/shop/README.md](samples/shop/README.md): the sample service the demo and tests investigate.
