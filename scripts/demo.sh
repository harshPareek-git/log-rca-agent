#!/usr/bin/env bash
# End-to-end demo: the sample shop goes from v1 to a broken v2, Prometheus notices, Alertmanager calls
# the agent, the agent investigates, a reviewer signs off and the report is published.
#
#   1. start the stack: Postgres, Redis, Neo4j, Loki + Alloy, Prometheus, Alertmanager (compose),
#      the API on :8000 and the worker, and a local GitHub/Slack stand-in (scripts/publish_stub.py)
#   2. deploy shop v1 and send it orders; record the deployment
#   3. roll out shop v2 (its checkout reads a config key that was renamed) and keep the orders coming
#   4. wait for the alert: ServiceErrorRateHigh -> Alertmanager -> POST /webhooks/alertmanager -> incident
#   5. wait for the investigation; check the report names the v2 commit and charge_card, with evidence
#   6. accept the hypotheses, mark the report reviewed, publish it; show the GitHub issue and Slack post
#
# Usage: scripts/demo.sh [--keep]
#   AGENT_MODEL=heuristic (default): the free scripted model, no credentials.
#   AGENT_MODEL=claude-opus-5-5: Claude (needs `ant auth login` or ANTHROPIC_API_KEY; costs money).
#   PUBLISH=real: publish to PUBLISH_GITHUB_REPO / SLACK_WEBHOOK_URL from your environment instead of the stand-in.
#   --keep: leave the API, worker and stand-in running afterwards (the UI stays up on :8000).
# Needs ports 8000 (Alertmanager posts there), 9101 and 8765 free. Takes about 8 minutes.
set -euo pipefail
cd "$(dirname "$0")/.."

KEEP=${1:-}
export AGENT_MODEL=${AGENT_MODEL:-heuristic}
PUBLISH=${PUBLISH:-stub}
B=http://127.0.0.1:8000
SHOP=http://127.0.0.1:8001
DEMO=.cache/demo
COMPOSE=(docker compose -f deploy/docker-compose.yml --profile observability)
mkdir -p "$DEMO" && chmod 700 "$DEMO"

say() { printf '\n\033[1m== %s\033[0m  (%s)\n' "$1" "$(date -u +%T)"; }
fail() { printf '\n\033[31mFAILED: %s\033[0m\n' "$1"; exit 1; }
json() { python3 -c "import json, sys; d = json.load(sys.stdin); $1"; }
api() { curl -sS -m 30 -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' "$@"; }
quote() { python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$1"; }
listening() { lsof -nP -iTCP:"$1" -sTCP:LISTEN >/dev/null 2>&1; }

PIDS=()
TRAFFIC_PID=
cleanup() {
  if [ -n "$TRAFFIC_PID" ]; then kill "$TRAFFIC_PID" 2>/dev/null; wait "$TRAFFIC_PID" 2>/dev/null; fi
  if [ "$KEEP" != --keep ] && [ ${#PIDS[@]} -gt 0 ]; then kill "${PIDS[@]}" 2>/dev/null || true; fi
}
trap cleanup EXIT

# --- 1. the stack -------------------------------------------------------------------------------
say "1. stack"
for port in 8000 9101 8765; do
  listening "$port" && fail "port $port is in use (stop the API/worker running there first)"
done
"${COMPOSE[@]}" up -d --wait postgres redis neo4j loki alloy prometheus alertmanager >/dev/null 2>&1 \
  || fail "docker compose up failed"
uv run alembic upgrade head >/dev/null 2>&1 || fail "migrations failed"

# A demo admin (admin may also review). Only the token's hash goes to the API; the token stays in .cache/demo.
[ -s "$DEMO/token" ] || (umask 077; openssl rand -hex 32 > "$DEMO/token")
TOKEN=$(cat "$DEMO/token")
SHA=$(printf %s "$TOKEN" | shasum -a 256 | cut -d' ' -f1)
export API_USERS="[{\"name\": \"demo-reviewer\", \"role\": \"admin\", \"token_sha256\": \"$SHA\"}]"
export PUBLIC_BASE_URL=$B
export ALERT_MERGE_MINUTES=0  # each run is its own outage, even when runs are minutes apart
if [ "$PUBLISH" = stub ]; then
  export PUBLISH_GITHUB_REPO=demo/incidents PUBLISH_GITHUB_TOKEN=stub GITHUB_API_URL=http://127.0.0.1:8765 \
         SLACK_WEBHOOK_URL=http://127.0.0.1:8765/slack
  uv run python scripts/publish_stub.py > "$DEMO/stub.log" 2>&1 & PIDS+=($!)
fi
# The compose shop is the target; no Kubernetes for this run.
unset K8S_API_URL K8S_TOKEN_FILE K8S_CA_FILE
uv run fastapi run src/rca/api/app.py --port 8000 > "$DEMO/api.log" 2>&1 & PIDS+=($!)
uv run arq rca.worker.WorkerSettings > "$DEMO/worker.log" 2>&1 & PIDS+=($!)
for _ in $(seq 60); do curl -sf -m 3 "$B/readyz" >/dev/null && break; sleep 1; done
curl -sf -m 3 "$B/readyz" >/dev/null || fail "API not ready (see $DEMO/api.log)"
echo "API ready on :8000 (model: $AGENT_MODEL, publishing to: $PUBLISH)"

# The shop's code: this repo, indexed at its release tags.
REPO=$(api "$B/repos?limit=100" | json 'print(next((r["id"] for r in d["items"] if r["name"] == "shop"), ""))')
if [ -z "$REPO" ]; then
  REPO=$(api -X POST "$B/repos" -d "{\"name\": \"shop\", \"url\": \"$PWD\", \"subdir\": \"samples/shop\",
                                      \"release_pattern\": \"shop-v*\"}" | json 'print(d["id"])')
fi
api -X POST "$B/repos/$REPO/sync" -o /dev/null
for _ in $(seq 120); do
  STATUS=$(api "$B/repos?limit=100" | json 'print(next(r["sync_status"] for r in d["items"] if r["name"] == "shop"))')
  case $STATUS in ready) break ;; failed) fail "repo sync failed (see $DEMO/worker.log)" ;; esac
  sleep 3
done
api -X POST "$B/services" -d '{"name": "shop", "repo": "shop"}' -o /dev/null || true
echo "repo shop: $STATUS"

traffic() {  # orders until killed; 500s are what v2 is about
  while true; do uv run python samples/shop/traffic.py --orders 3 --url "$SHOP" >>"$DEMO/traffic.log" 2>&1 || true; sleep 2; done
}
deploy() {  # $1: release tag
  # --force-recreate: a fresh process, so the shop's in-memory stock starts full
  SHOP_VERSION=${1#shop-} "${COMPOSE[@]}" up -d --force-recreate shop >/dev/null 2>&1
  for _ in $(seq 30); do curl -sf -m 2 "$SHOP/health" >/dev/null && break; sleep 1; done
  api -X POST "$B/deployments" -d "{\"service\": \"shop\", \"env\": \"prod\", \"ref\": \"$1\", \"deployed_at\": \"$(date -u +%FT%TZ)\"}" \
    -o /dev/null -w "deployment $1 recorded: %{http_code}\n"
}

# --- 2. v1 --------------------------------------------------------------------------------------
say "2. deploy shop v1, send orders for 90 s"
deploy shop-v1
: > "$DEMO/traffic.log"
traffic & TRAFFIC_PID=$!
sleep 90
python3 - "$DEMO/traffic.log" <<'PY'
import ast, collections, sys
total = collections.Counter()
for line in open(sys.argv[1]):
    if line.startswith("responses: "):
        total.update(ast.literal_eval(line.split(": ", 1)[1]))
print("v1 responses:", dict(sorted(total.items())), "(409: sold out, 402: card declined; both normal)")
PY

# An alert from an earlier run must be over first: while it fires, v2's errors would only repeat it.
firing() { curl -s -m 5 http://127.0.0.1:9090/api/v1/alerts | json '
print(sum(1 for a in d["data"]["alerts"] if a["labels"].get("service") == "shop" and a["state"] != "inactive"))'; }
if [ "$(firing)" != 0 ]; then
  echo "an earlier shop alert is still active; waiting for it to resolve"
  for _ in $(seq 60); do [ "$(firing)" = 0 ] && break; sleep 5; done
fi

# --- 3. v2 --------------------------------------------------------------------------------------
say "3. roll out shop v2"
V2_AT=$(date -u +%FT%TZ)
deploy shop-v2

# --- 4. the alert -------------------------------------------------------------------------------
say "4. waiting for Prometheus -> Alertmanager -> the agent (about 2-3 min)"
INCIDENT=
for _ in $(seq 100); do
  INCIDENT=$(api "$B/incidents?service=shop&limit=5" | json "
print(next((i['id'] for i in d['items'] if i['started_at'] >= '$V2_AT'[:16]), ''))")
  [ -n "$INCIDENT" ] && break
  sleep 6
done
[ -n "$INCIDENT" ] || fail "no alert arrived within 10 min (Prometheus: http://127.0.0.1:9090/alerts)"
api "$B/incidents/$INCIDENT" | json 'print("incident:", d["title"], "| started", d["started_at"])'

# --- 5. the investigation -----------------------------------------------------------------------
say "5. investigating"
for _ in $(seq 150); do
  STATUS=$(api "$B/incidents/$INCIDENT" | json 'print(d.get("investigation_status"))')
  case $STATUS in done|failed|incomplete) break ;; esac
  sleep 6
done
kill "$TRAFFIC_PID" 2>/dev/null || true; wait "$TRAFFIC_PID" 2>/dev/null || true; TRAFFIC_PID=
[ "$STATUS" = done ] || fail "investigation ended $STATUS (see $DEMO/worker.log)"
RUN=$(api "$B/incidents/$INCIDENT/investigations" | json 'print(d[0]["id"])')
api "$B/investigations/$RUN" > "$DEMO/run.json"
api "$B/investigations/$RUN/evidence" > "$DEMO/evidence.json"

# The answer: the one commit between shop-v1 and shop-v2 that changed the shop's code.
BUG_SHA=$(git log --format=%H shop-v1..shop-v2 -- samples/shop/app.py | head -1)
python3 - "$DEMO/run.json" "$DEMO/evidence.json" "$BUG_SHA" <<'PY' || fail "the report doesn't name the v2 commit and function"
import json, sys
run, evidence, bug = json.load(open(sys.argv[1])), json.load(open(sys.argv[2])), sys.argv[3]
saved, report = run["report"], run["report"]["report"]
rc = report["root_cause"]
ids = {e["id"] for e in evidence}
cited = set(rc["evidence"]) | {e for k in ("summary", "impact") for e in report[k]["evidence"]}
print(f"model {run['model']}, cost ${run['cost_usd']:.2f}, {len(evidence)} tool calls, confidence {report['confidence']}")
print("summary:   ", report["summary"]["text"])
print("root cause:", rc["summary"])
print(f"commit {rc['commit']}  function {rc['function']}  line {rc['line']}  evidence {rc['evidence']}")
checks = {
    "report is valid": saved["valid"],
    f"names the v2 commit ({bug[:10]})": bool(rc["commit"]) and bug.startswith(rc["commit"]),
    "names charge_card": (rc["function"] or "").endswith("::charge_card"),
    "root cause cites evidence": bool(rc["evidence"]),
    "every citation exists": cited <= ids,
}
for name, ok in checks.items():
    print(("  ok    " if ok else "  FAIL  ") + name)
sys.exit(0 if all(checks.values()) else 1)
PY

# --- 6. review and publish ----------------------------------------------------------------------
say "6. review and publish"
R="$B/investigations/$RUN/review"
for key in $(api "$R" | json 'print("\n".join(h["key"] for h in d["hypotheses"]))'); do
  api -X PUT "$R/hypotheses/$(quote "$key")" -d '{"verdict": "accepted", "note": "checked against the diff and the logs"}' \
    -o /dev/null -w "verdict on $key: %{http_code}\n"
done
api -X POST "$R/status" -d '{"to": "reviewed"}' -o /dev/null -w "reviewed: %{http_code}\n"
api -X POST "$R/status" -d '{"to": "published", "note": "demo"}' -o /dev/null -w "published: %{http_code}\n"
for _ in $(seq 30); do
  N=$(api "$R" | json 'print(sum(1 for p in d["publications"] if p["publish_count"] and not p["last_error"]))')
  [ "$N" -ge 1 ] && break
  sleep 2
done
api "$R" > "$DEMO/review.json"
python3 - "$DEMO/review.json" <<'PY'
import json, sys
for p in json.load(open(sys.argv[1]))["publications"]:
    print(f"{p['target']:7} {p['url'] or ''}  published {p['publish_count']}x  {p['last_error'] or ''}")
PY
if [ "$PUBLISH" = stub ]; then
  echo; echo "--- the GitHub issue (stand-in), first lines:"
  curl -s http://127.0.0.1:8765/issues/1 | head -12
fi

say "done"
echo "incident: $B/ui/incidents/$INCIDENT"
echo "logs:     $DEMO/{api,worker,traffic}.log"
[ "$KEEP" = --keep ] && echo "left running (pids ${PIDS[*]}); stop with: kill ${PIDS[*]}"
exit 0
