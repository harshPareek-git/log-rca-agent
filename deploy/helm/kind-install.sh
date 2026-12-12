#!/usr/bin/env bash
# Install the chart on the kind cluster and point it at the sample shop:
#   1. build the image and load it into kind
#   2. helm upgrade --install (namespace rca), with an admin API token and the host in the egress allowlist
#   3. copy a mirror of this repo onto the worker's volume and register it as the shop's repo
#   4. register the shop service and wait for the repo to be indexed
# Needs: deploy/k8s/up.sh done, the compose observability profile up (Loki, Prometheus, Jaeger).
# The admin token is written to .cache/kind/admin-token (gitignored); it is never printed.
# Afterwards: kubectl -n rca port-forward svc/rca-agent-api 8010:8000, then http://127.0.0.1:8010/ui/incidents
set -euo pipefail
cd "$(dirname "$0")/../.."
CLUSTER=${CLUSTER:-rca}
NS=${NS:-rca}
PORT=${PORT:-8010}
k() { kubectl --context "kind-$CLUSTER" "$@"; }

echo "== image"
docker build -q -t rca-agent:dev . >/dev/null
kind load docker-image rca-agent:dev --name "$CLUSTER" >/dev/null

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"; [ -n "${PF:-}" ] && kill "$PF" 2>/dev/null || true' EXIT

echo "== admin token"
mkdir -p .cache/kind && chmod 700 .cache/kind
[ -s .cache/kind/admin-token ] || (umask 077; openssl rand -hex 32 > .cache/kind/admin-token)
TOKEN=$(cat .cache/kind/admin-token)
SHA=$(printf %s "$TOKEN" | shasum -a 256 | cut -d' ' -f1)
# Docker Desktop's address for the host, where the compose Loki, Prometheus and Jaeger listen.
HOST_IP=$(docker exec "$CLUSTER-control-plane" getent ahostsv4 host.docker.internal | awk 'NR==1 {print $1}')
# Values that depend on this machine (JSON is YAML): the admin's token hash, the host in the egress allowlist.
(umask 077; python3 - "$SHA" "$HOST_IP" > "$TMP/local-values.yaml" <<'PY'
import json, sys
sha, host = sys.argv[1:]
users = [{"name": "kind-admin", "role": "admin", "token_sha256": sha}]
egress = [{"cidr": "0.0.0.0/0", "except": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16"],
           "ports": [443]},
          {"cidr": f"{host}/32", "ports": [3100, 9090, 4318]}]  # Loki, Prometheus, OTLP on the host
print(json.dumps({"secrets": {"API_USERS": json.dumps(users)}, "networkPolicy": {"egress": egress}}))
PY
)

echo "== helm (host $HOST_IP)"
helm upgrade --install rca-agent deploy/helm/rca-agent --kube-context "kind-$CLUSTER" -n "$NS" --create-namespace \
  -f deploy/helm/kind-values.yaml -f "$TMP/local-values.yaml" --wait --timeout 10m >/dev/null
k -n "$NS" rollout restart deploy/rca-agent-api deploy/rca-agent-worker >/dev/null  # pick up a rebuilt :dev image
k -n "$NS" rollout status deploy/rca-agent-api --timeout 5m >/dev/null
k -n "$NS" rollout status deploy/rca-agent-worker --timeout 5m >/dev/null

echo "== repo mirror -> worker volume"
WORKER=$(k -n "$NS" get pod -l app.kubernetes.io/component=worker -o jsonpath='{.items[0].metadata.name}')
git clone -q --mirror . "$TMP/shop.git"
k -n "$NS" exec "$WORKER" -- sh -c 'rm -rf /data/mirrors/shop.git && mkdir -p /data/mirrors'
k -n "$NS" cp "$TMP/shop.git" "$WORKER:/data/mirrors/shop.git" >/dev/null

echo "== register the shop"
k -n "$NS" port-forward svc/rca-agent-api "$PORT:8000" >/dev/null 2>&1 & PF=$!
for _ in $(seq 30); do curl -sf "http://127.0.0.1:$PORT/readyz" >/dev/null && break; sleep 1; done
api() { curl -sS -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' "$@"; }
BASE="http://127.0.0.1:$PORT"
REPO=$(api "$BASE/repos" | python3 -c 'import json,sys; print(next((r["id"] for r in json.load(sys.stdin)["items"] if r["name"] == "shop"), ""))')
if [ -z "$REPO" ]; then
  REPO=$(api -X POST "$BASE/repos" -d '{"name": "shop", "url": "file:///data/mirrors/shop.git", "subdir": "samples/shop",
                                         "release_pattern": "shop-v*"}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
else
  api -X POST "$BASE/repos/$REPO/sync" >/dev/null
fi
api -X POST "$BASE/services" -d '{"name": "shop", "repo": "shop"}' -o /dev/null || true
for _ in $(seq 120); do
  STATUS=$(api "$BASE/repos" | python3 -c 'import json,sys; print(next(r["sync_status"] for r in json.load(sys.stdin)["items"] if r["name"] == "shop"))')
  case $STATUS in ready) break ;; failed) echo "repo sync failed"; exit 1 ;; esac
  sleep 5
done
echo "repo: $STATUS"
k -n "$NS" get pods -l app.kubernetes.io/instance=rca-agent
