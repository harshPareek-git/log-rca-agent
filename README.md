# Log RCA Agent

A FastAPI service that does root cause analysis (RCA) on application logs. You give it a
time window; it reads the log lines in that window, asks an LLM what went wrong, and returns
the root cause, the log lines that prove it, and a confidence score.

## Architecture

```mermaid
flowchart LR
    client([Client / curl / Swagger UI])

    subgraph pkg["src/rca package"]
        subgraph api["api/ (HTTP layer)"]
            app["app.py<br/>create_app()"]
            routes["routes.py<br/>routes + error → status"]
        end
        subgraph core["core/ (no web code)"]
            analysis["analysis.py<br/>prompt · validate · retry"]
            reader["log_reader.py<br/>read_window() · search()"]
            llm["llm.py<br/>complete()"]
            models["models.py<br/>Pydantic models"]
        end
        config["config.py<br/>paths"]
    end

    logfile[("logs/app.log")]
    openrouter{{"OpenRouter API<br/>(LLM_MODEL)"}}
    gen["scripts/gen_logs.py"]
    tests["tests/test_api.py"]

    client -- "GET /health<br/>GET /logs/search<br/>POST /rca" --> app
    app -- includes --> routes
    routes -. validates with .-> models
    routes -- "/logs/search" --> reader
    routes -- "/rca" --> analysis
    analysis --> reader
    reader --> logfile
    analysis --> llm
    llm -- "HTTPS, OPENROUTER_API_KEY" --> openrouter
    config -. "LOG_FILE, ENV_FILE" .-> app
    gen -- writes --> logfile
    tests -- "TestClient(create_app())" --> app
    tests -. "mocks llm.complete" .-> llm
```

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
├── config.py          project paths (.env, logs/app.log)
├── api/               HTTP layer: knows FastAPI, no analysis logic
│   ├── app.py         create_app(log_file=...) factory + the `app` instance
│   └── routes.py      routes; turns core errors into status codes
└── core/              logic: no FastAPI, reusable from scripts, workers, a CLI
    ├── analysis.py    analyze(): prompt, LLM call, validation, retry
    ├── log_reader.py  read_window() and search() over the log file
    ├── llm.py         thin OpenRouter client; the only code that talks to the network
    └── models.py      Pydantic models for the request, the LLM's reply, and the response
scripts/
├── gen_logs.py        generates a fake log with a DB-timeout incident
└── first_llm_call.py  RCA-4 one-off: summarize 20 lines with llm.complete()
tests/test_api.py      API tests, with the LLM call mocked
```

`create_app()` builds a fresh app each call, so tests (or a future worker) can pass their own
settings, such as a different `log_file`, instead of patching globals.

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

## Setup

```bash
uv sync
echo 'OPENROUTER_API_KEY=sk-or-...' > .env
```

`.env` is gitignored. Optional: set `LLM_MODEL` to choose a model (default `openrouter/free`,
which routes to a random free model).

## Run

```bash
uv run fastapi dev src/rca/api/app.py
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

## Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/health` | Health check |
| GET | `/logs/search?q=&limit=` | Case-insensitive text search over the log (`limit` 1–1000, default 100) |
| POST | `/rca` | Root cause analysis for `{start, end}` (local times, no timezone, like the log) |

`/rca` errors:

| Status | When |
|--------|------|
| 404 | Log file missing, or no log lines in the window |
| 422 | Bad request (`end` before `start`, timezone given) or more than 300 lines in the window |
| 502 | The LLM failed or gave no valid answer after 2 attempts |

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

The three tests cover `/health`, `/logs/search`, and `/rca`. The `/rca` test replaces
`llm.complete` with a fake, so it needs no network or API key and runs in under a second.
