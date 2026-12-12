# Runbook

What to check and what to do when the Log RCA Agent misbehaves. Each entry gives the symptom, how to
confirm it, and the fix. Commands assume the API is at `$RCA` (e.g. `http://127.0.0.1:8000`) and `$T`
is `Authorization: Bearer <token>` for a reviewer or admin (see the README's setup step 2).

- [First look](#first-look)
- [A connector is down](#a-connector-is-down)
- [An investigation ran out of budget](#an-investigation-ran-out-of-budget)
- [An investigation failed or is stuck](#an-investigation-failed-or-is-stuck)
- [A repo won't sync or reindex](#a-repo-wont-sync-or-reindex)
- [Alerts don't open incidents](#alerts-dont-open-incidents)
- [A report won't publish](#a-report-wont-publish)
- [Sign-in problems](#sign-in-problems)

## First look

```bash
curl -s $RCA/readyz          # {"status": "ready", "checks": {"postgres": "ok", "redis": "ok", "neo4j": "ok"}}
curl -s $RCA/metrics | grep -E '^rca_(investigations_total|tool_calls_total|llm_cost_usd_total)'
curl -s -H "$T" "$RCA/incidents?limit=5"                     # newest incidents and their investigation_status
curl -s -H "$T" $RCA/incidents/<id>/investigations           # its runs: status, stop_reason, error, cost
```

- **Logs** are JSON lines on stdout, from the API and the worker alike. A request's lines share a
  `request_id` (also in the `X-Request-ID` response header). An investigation's lines carry
  `incident_id` and `investigation_id`. Filter with `jq 'select(.incident_id == "<id>")'`. On
  Kubernetes: `kubectl -n rca logs deploy/rca-agent-worker`.
- **Traces**: with `OTEL_EXPORTER_OTLP_ENDPOINT` set, each investigation is one trace in Jaeger. It
  has a span per model turn (tokens, cost) and per tool call (`tool <name>`, with error status when it failed).
- **The UI**: the incident page shows each run's evidence. Tool calls that failed are marked
  `(error)` and include the connector's message.

Investigation statuses: `queued` and `running` (in progress); `done`, with `stop_reason=end_turn`
(finished normally); `incomplete` (a budget, the turn limit or a refusal stopped it, and the report
is partial); `failed` (no report).

## A connector is down

The agent's tools never throw. A connector failure becomes **evidence with an error**: the model
sees `UpstreamError: loki: ...` as the tool result and carries on with the other tools. An outage
therefore doesn't stop investigations. It makes their reports weaker, typically with lower
confidence or a root cause that cites only what was reachable. Every connector retries timeouts,
connection errors, 429 and 5xx twice, with backoff, before giving up.

**Confirm**: `rca_tool_calls_total{outcome="error"}` rising for one tool, or `(error)` items in a
run's evidence.

| Down | What you see | What to do |
|---|---|---|
| **Loki** | `search_logs` / `find_log_source` errors; context packs with no first errors | Check `LOKI_URL` from the worker: `curl $LOKI_URL/ready`. On Kubernetes, check the NetworkPolicy allows it (`networkPolicy.egress`). Then re-run the affected investigations (below). |
| **Prometheus** | `query_metric` / `service_health` errors | Same, with `PROMETHEUS_URL` and `/-/ready`. |
| **Kubernetes API** | `rollout_history` / `k8s_events` errors: `403` (RBAC) or a timeout | `403`: the Role in `watch.namespace` is missing or names another namespace. Check `K8S_NAMESPACE`. A timeout: the API server's address changed, so run `helm upgrade` again (it looks up the address) or set `networkPolicy.kubeApi.cidrs`. Outside a cluster, check that `K8S_TOKEN_FILE` hasn't expired. |
| **GitHub** | GitHub connector errors, `401`/`403`/`429` | Rotate `GITHUB_TOKEN`; for `429`, wait for the rate-limit reset. Code and history tools read the local checkout, so they keep working. |
| **Claude (Anthropic API)** | runs end `failed`, `stop_reason=api_error:<Class>` | Check the provider's status page; `APIConnectionError` on Kubernetes usually means egress to port 443 is blocked. Re-run with `POST /incidents/<id>/investigate` (a failed run is retried). |
| **Neo4j** | `/readyz` says `neo4j: failed`; graph endpoints answer `503 code graph unavailable`; code tools error | Restart Neo4j and check its disk. Once it is back, the worker's `mirror_runtime` job (every 5 minutes) rewrites services, deployments and incidents into the graph. A repo indexed during the outage needs `POST /repos/<id>/sync?reindex=true`. |
| **Postgres** | `/readyz` says `postgres: failed`; the API answers 5xx, including the Alertmanager webhook | Restore Postgres. Alertmanager retries failed webhook deliveries, so alerts from the outage arrive afterwards. |
| **Redis** | `/readyz` says `redis: failed`; `POST .../investigate` answers `503 job queue unavailable`; alerts open incidents with `investigation_enqueued: false` | Restore Redis, then start what was missed: `curl -X POST -H "$T" $RCA/incidents/<id>/investigate` for each incident with no investigation (`investigation_status: null`). |

**After an outage**, re-run the investigations that ran during it, since their evidence is
incomplete. A new run is added to the incident; the old one is kept:

```bash
curl -X POST -H "$T" "$RCA/incidents/<id>/investigate?rerun=true"
```

## An investigation ran out of budget

**Symptom**: the run is `incomplete`, with `stop_reason=budget:<cap>`. The cap is `seconds`,
`tool_calls`, `tokens` or `cost_usd`. The report says it is **partial**: the model wrote it from
the evidence it had when the cap was reached. The report's `budget` block shows what was used
against each limit.

**Check** whether this is one hard incident or a pattern:

```bash
curl -s -H "$T" $RCA/investigations/<run id> | jq '.report.budget, .stop_reason, .cost_usd'
curl -s $RCA/metrics | grep rca_investigation_cost_usd     # histogram: are many runs near the cap?
```

| Cap reached | Likely cause | Fix |
|---|---|---|
| `tool_calls` (60) | the model kept searching: no clear first error, or a noisy service | Read the evidence. If the searches were reasonable, raise `AGENT_MAX_TOOL_CALLS` |
| `seconds` (900) | slow connectors (look at `rca_tool_call_seconds`), or many large log queries | Fix the slow connector first; then raise `AGENT_MAX_SECONDS` (the job itself is cancelled at 30 minutes) |
| `tokens` / `cost_usd` | very large tool outputs, or a long investigation on an expensive model | Narrow `LOKI_MAX_LINES`; raise `AGENT_MAX_TOTAL_TOKENS` / `AGENT_MAX_COST_USD` only knowingly |

Then run it again. Budget settings are read when the worker starts, so restart the worker
(`kubectl -n rca rollout restart deploy/rca-agent-worker`) before re-running:

```bash
curl -X POST -H "$T" "$RCA/incidents/<id>/investigate?rerun=true"
```

`incomplete` with `stop_reason=refusal` means the model declined the request and its fallback did
too. Look for unusual content in the evidence, such as an attack payload in a log line. A partial
report is never shown as complete, and it can still be reviewed and published, marked as partial.

## An investigation failed or is stuck

| `stop_reason` | Meaning | Fix |
|---|---|---|
| `not_configured` | no Claude credentials in the worker | `ant auth login` where the worker runs, or set `ANTHROPIC_API_KEY`; restart the worker; `POST .../investigate` |
| `api_error:<Class>` | the Messages API failed after the SDK's retries | see "Claude" above |
| `invalid_report` | the report still cited missing evidence after revisions | read `report.problems`; usually a prompt or model issue, so record the incident as an eval case |
| `crashed` | an exception in the agent (the `error` field has it) | look up the traceback in the worker log by `investigation_id`; file a bug |

**Stuck in `queued`**: no worker is consuming the queue. Check the worker is running; on Kubernetes
its liveness probe (`python -m rca.worker_alive`) restarts it when its health key in Redis goes stale.

**Stuck in `running` for longer than 30 minutes**: the worker process died mid-run (killed, out of
memory). The arq job is not retried (`max_tries=1`), so nothing will finish it. Mark it failed and
start it again:

```sql
-- psql: kubectl -n rca exec -it rca-agent-postgresql-0 -- psql -U rca rca
UPDATE investigations SET status = 'failed', stop_reason = 'crashed', error = 'worker died', finished_at = now()
 WHERE incident_id = '<id>' AND status = 'running';
UPDATE incidents SET investigation_status = 'failed' WHERE id = '<id>';
```

```bash
curl -X POST -H "$T" $RCA/incidents/<id>/investigate
```

If workers are being OOM-killed (`kubectl describe pod` shows `OOMKilled`), raise
`worker.resources.limits.memory`. Indexing a large repo and embedding its code are the heavy parts.

## A repo won't sync or reindex

```bash
curl -s -H "$T" "$RCA/repos?limit=100" | jq '.items[] | {name, sync_status, sync_error, synced_sha, last_synced_at}'
```

`sync_status` goes `pending` → `syncing` → `ready` or `failed`, and `sync_error` says why:

| `sync_error` starts with | Cause | Fix |
|---|---|---|
| `env var RCA_GIT_TOKEN_<NAME> is not set` | the repo's `auth_ref` names a token the worker doesn't have | set it in the worker's environment (Kubernetes: the secret), restart the worker, sync |
| a git message: `Authentication failed`, `Repository not found`, `could not resolve host` | wrong URL, expired token, or no egress to the git host | check the URL and token; on Kubernetes allow the git host in `networkPolicy.egress` |
| a parser error (`code-review-graph ...`) | the parser crashed or timed out on this checkout | run it by hand: `$PARSER_BIN build --repo REPO_CACHE_DIR/<name> --data-dir /tmp/crg`; check `PARSER_BIN` exists in the worker |
| `overlay ...` | `OVERLAY_FILE` doesn't parse | fix the file; the error names the line |
| `graph store: ...` | Neo4j was down or refused the write | see "Neo4j" above |
| `internal error: CancelledError` | the job hit its 30-minute timeout (a very large first clone) | sync again: the half-finished clone is discarded and cloned afresh |

Then sync again. A sync **skips** when the remote head hasn't changed, so force a full re-parse
after fixing the parser, the overlay or the graph:

```bash
curl -X POST -H "$T" "$RCA/repos/<repo id>/sync?reindex=true"
curl -X POST -H "$T" "$RCA/repos/<repo id>/sync?ref=v2.3.0"     # one release, branch or sha
```

**Stuck in `syncing`**: the worker died mid-sync. A new `POST .../sync` starts over; the checkout
is updated in place.

**Deployments with `sha: null`**: the deployment's `ref` wasn't a release in the graph yet. It is
resolved after the repo's next successful sync, so sync the repo.

**Disk full** (`No space left on device` in `sync_error`): checkouts live in `REPO_CACHE_DIR` and
parser data in `GRAPH_CACHE_DIR`. On Kubernetes, both are on the worker's volume, so raise
`worker.persistence.size`.

## Alerts don't open incidents

1. Is the alert firing? Look at `http://<prometheus>/alerts`. Every alert needs a `service` label;
   alerts without one are skipped (`"action": "ignored"` in the webhook's answer).
2. Did Alertmanager deliver it? Its log shows failed webhook calls. A `401` means
   `ALERTMANAGER_TOKEN` and the receiver's `http_config.authorization` don't match.
3. Did the agent merge it? An alert for a service with an open incident that started within
   `ALERT_MERGE_MINUTES` joins that incident (`"action": "merged"`). The same alert re-sent is
   `"repeat"`. Both are by design. Lower `ALERT_MERGE_MINUTES` if unrelated outages are being merged.
4. API logs: `alertmanager` lines list the action taken for each alert.

## A report won't publish

```bash
curl -s -H "$T" $RCA/investigations/<run id>/review | jq '.status, .publications'
```

- **Status isn't `published`**: publishing needs `draft` → `reviewed` → `published`. `reviewed`
  needs a verdict on every hypothesis; the `409` message names the ones that are missing.
- **A publication has `last_error`**: GitHub `401`/`403` means `PUBLISH_GITHUB_TOKEN` can't write
  issues in `PUBLISH_GITHUB_REPO`. `404` means a wrong repo name. A Slack `404 no_service` means
  the webhook URL was revoked. Fix it, restart the worker, then publish again:
  `curl -X POST -H "$T" $RCA/investigations/<run id>/review/publish`. Publishing again updates the
  same GitHub issue (found by the incident marker in its body) instead of opening another.
- **No publication at all**: neither target is configured, or the worker didn't take the job.
  Check the worker log for `publish`.

## Sign-in problems

- **The app won't start**: `OIDC_ISSUER needs OIDC_CLIENT_ID and SESSION_SECRET`, or
  `AUTH_REQUIRED needs a way to sign in`. Set what the message names.
- **The provider says the redirect URI is invalid**: register `$PUBLIC_BASE_URL/auth/callback`
  exactly, and check that `PUBLIC_BASE_URL` is the address people use (scheme, host and port).
- **Signed in, but only a viewer**: the ID token has no groups, or the claim is named differently.
  Check `/auth/me`, then `OIDC_GROUPS_CLAIM`, `OIDC_REVIEWER_GROUPS` and `OIDC_ADMIN_GROUPS`. Some
  providers send groups only when the `groups` scope is requested and allowed for the client.
- **Signed out after every deploy**: `SESSION_SECRET` changed. Keep it in the secret store, not
  generated per pod.
- **A script gets `401`/`403`**: `401` means a missing or unknown token (`API_USERS` holds its
  SHA-256). `403` means the role is too low: writes need a reviewer, and repos, services and
  deployments need an admin.
