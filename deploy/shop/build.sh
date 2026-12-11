#!/usr/bin/env bash
# Build rca-shop:<version> images from the shop-<version> git tags, e.g.
#   deploy/shop/build.sh            # v1 and v2
#   deploy/shop/build.sh v2
# The tag's samples/shop files go into a temporary build context with this folder's Dockerfile,
# so the tags themselves stay exactly as released.
set -euo pipefail
root=$(git rev-parse --show-toplevel)
here="$root/deploy/shop"
versions=("$@")
[ ${#versions[@]} -eq 0 ] && versions=(v1 v2)
for v in "${versions[@]}"; do
  ctx=$(mktemp -d)
  trap 'rm -rf "$ctx"' EXIT
  git -C "$root" show "shop-$v:samples/shop/app.py" > "$ctx/app.py"
  git -C "$root" show "shop-$v:samples/shop/config.toml" > "$ctx/config.toml"
  cp "$here/Dockerfile" "$here/logging.json" "$here/metrics.py" "$ctx/"
  docker build --quiet --build-arg "VERSION=$v" -t "rca-shop:$v" "$ctx" >/dev/null
  echo "built rca-shop:$v from shop-$v ($(git -C "$root" rev-parse --short "shop-$v^{commit}"))"
  rm -rf "$ctx"
  trap - EXIT
done
