#!/usr/bin/env bash
# Create the local kind cluster "rca" (if needed), load the shop images, deploy the shop at v1
# (its settings in the shop-config ConfigMap), a read-only ServiceAccount and a log shipper that
# sends the shop pods' logs to the compose Loki (start the observability profile first), then write what the Kubernetes connector needs to .cache/k8s/:
#   token (the ServiceAccount's), ca.crt, api_url
# Use it with:  K8S_API_URL=$(cat .cache/k8s/api_url) K8S_TOKEN_FILE=.cache/k8s/token \
#               K8S_CA_FILE=.cache/k8s/ca.crt K8S_NAMESPACE=shop
# Delete it all with: kind delete cluster --name rca
set -euo pipefail
root=$(git rev-parse --show-toplevel)
here="$root/deploy/k8s"
cluster=${KIND_CLUSTER:-rca}
ctx="kind-$cluster"

if ! kind get clusters 2>/dev/null | grep -qx "$cluster"; then
  kind create cluster --name "$cluster" --config "$here/kind.yaml" --wait 120s
fi
docker image inspect grafana/alloy:v1.9.1 >/dev/null 2>&1 || docker pull grafana/alloy:v1.9.1
kind load docker-image grafana/alloy:v1.9.1 --name "$cluster" >/dev/null
for v in v1 v2; do
  docker image inspect "rca-shop:$v" >/dev/null 2>&1 || "$root/deploy/shop/build.sh" "$v"
  kind load docker-image "rca-shop:$v" --name "$cluster" >/dev/null
done
kubectl --context "$ctx" create namespace shop --dry-run=client -o yaml | kubectl --context "$ctx" apply -f - >/dev/null
# the shop's settings as a ConfigMap, so config changes show up in the deploy timeline
kubectl --context "$ctx" -n shop create configmap shop-config --from-file=config.toml="$root/samples/shop/config.toml" \
  --dry-run=client -o yaml | kubectl --context "$ctx" apply -f - >/dev/null
kubectl --context "$ctx" apply -f "$here/shop.yaml" -f "$here/rbac.yaml" -f "$here/logging.yaml" >/dev/null
kubectl --context "$ctx" -n shop rollout status deployment/shop --timeout=180s

out="$root/.cache/k8s"
mkdir -p "$out"
umask 077
for _ in $(seq 1 30); do  # the token controller fills the secret a moment after it is created
  token=$(kubectl --context "$ctx" -n shop get secret rca-reader-token -o jsonpath='{.data.token}' || true)
  [ -n "$token" ] && break
  sleep 1
done
printf '%s' "$token" | base64 --decode > "$out/token"
kubectl --context "$ctx" -n shop get secret rca-reader-token -o jsonpath='{.data.ca\.crt}' | base64 --decode > "$out/ca.crt"
kubectl config view --raw -o jsonpath="{.clusters[?(@.name==\"$ctx\")].cluster.server}" > "$out/api_url"
echo "cluster $cluster ready: shop deployed; connector settings in $out (api_url, token, ca.crt)"
