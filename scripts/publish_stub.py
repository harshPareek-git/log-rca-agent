"""A local stand-in for GitHub's issues API and a Slack incoming webhook, for demos (scripts/demo.sh).

Point the worker at it and nothing leaves the machine:
    PUBLISH_GITHUB_REPO=demo/incidents PUBLISH_GITHUB_TOKEN=stub GITHUB_API_URL=http://127.0.0.1:8765
    SLACK_WEBHOOK_URL=http://127.0.0.1:8765/slack

    uv run python scripts/publish_stub.py [--port 8765]
    curl 127.0.0.1:8765/state        # issues (without bodies), comments, Slack messages, calls
    curl 127.0.0.1:8765/issues/1     # an issue's markdown body
"""

import argparse
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse

app = FastAPI(title="publish stub")
issues: dict[int, dict[str, Any]] = {}
comments: dict[int, list[str]] = {}
slack: list[dict[str, Any]] = []
calls: list[str] = []
BASE = "http://127.0.0.1:8765"


@app.get("/repos/{owner}/{repo}/issues")
async def list_issues(owner: str, repo: str, labels: str = "", page: int = 1) -> list[dict[str, Any]]:
    calls.append("list issues")
    return [i for i in issues.values() if labels in i.get("labels", [])] if page == 1 else []


@app.post("/repos/{owner}/{repo}/issues")
async def create_issue(owner: str, repo: str, request: Request) -> JSONResponse:
    calls.append("create issue")
    n = len(issues) + 1
    issues[n] = {"number": n, "html_url": f"{BASE}/issues/{n}", "state": "open", **await request.json()}
    return JSONResponse(issues[n], status_code=201)


@app.patch("/repos/{owner}/{repo}/issues/{number}")
async def update_issue(owner: str, repo: str, number: int, request: Request) -> dict[str, Any]:
    calls.append("update issue")
    if number not in issues:
        raise HTTPException(404)
    issues[number].update(await request.json())
    return issues[number]


@app.post("/repos/{owner}/{repo}/issues/{number}/comments")
async def add_comment(owner: str, repo: str, number: int, request: Request) -> JSONResponse:
    calls.append("comment")
    comments.setdefault(number, []).append((await request.json())["body"])
    return JSONResponse({"id": len(comments[number])}, status_code=201)


@app.post("/slack")
async def post_slack(request: Request) -> PlainTextResponse:
    calls.append("slack")
    slack.append(await request.json())
    return PlainTextResponse("ok")


@app.get("/state")
async def state() -> dict[str, Any]:
    shown = {n: {k: v for k, v in i.items() if k != "body"} | {"body_chars": len(i.get("body", ""))}
             for n, i in issues.items()}
    return {"issues": shown, "comments": comments, "slack": slack, "calls": calls}


@app.get("/issues/{number}")
async def issue_body(number: int) -> PlainTextResponse:
    if number not in issues:
        raise HTTPException(404)
    return PlainTextResponse(issues[number].get("body", ""))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8765)
    port = parser.parse_args().port
    BASE = f"http://127.0.0.1:{port}"
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
