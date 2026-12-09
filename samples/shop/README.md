# Sample shop

A tiny FastAPI shop that the RCA agent investigates: `checkout -> inventory -> payment`,
configured by `config.toml`, logging to `logs/shop.log` in the same line format as the agent's
`logs/app.log` (`YYYY-MM-DD HH:MM:SS LEVEL [service] order_id=N message`, with Python
tracebacks after errors).

## Versions

| Tag | Behaviour |
|-----|-----------|
| `shop-v1` | Works. Logs `INFO`, plus `WARNING` for declined cards and low stock. No errors. |
| `shop-v2` | Every checkout fails with `500`; `ERROR` + traceback per order. |

The v2 change looks like a harmless cleanup. Finding out why it breaks is the agent's job, so
the cause isn't spelled out here; `git diff shop-v1 shop-v2` shows the change.

## Run a version

From the repo root, check a version out into its own folder so your working tree is untouched:

```bash
git worktree add /tmp/shop-v2 shop-v2
uv run fastapi dev /tmp/shop-v2/samples/shop/app.py --port 8001
uv run python samples/shop/traffic.py --orders 30 --seed 1     # in another terminal
cat /tmp/shop-v2/samples/shop/logs/shop.log
git worktree remove --force /tmp/shop-v2                         # when done
```

`main` currently contains the v2 code, so `uv run fastapi dev samples/shop/app.py --port 8001`
runs v2.

`traffic.py` sends random orders (`--seed` makes the orders repeatable; card declines are still
random) and prints a count of response codes, e.g. `{200: 21, 402: 1, 409: 8}` on v1 and
`{500: 30}` on v2.
