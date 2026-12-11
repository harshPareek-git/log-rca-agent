"""A fake Messages API for agent tests: the Anthropic SDK (and its tool runner) talks to it over a
mock transport, so the real request/response loop runs. A `script` function plays the model: it
gets the request body and the turn number and returns the response content and stop reason."""

import json
from collections.abc import Callable
from typing import Any

import httpx2
from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient

Script = Callable[[dict[str, Any], int], tuple[list[dict[str, Any]], str]]


def tool_use(name: str, tool_input: dict[str, Any], n: int) -> dict[str, Any]:
    return {"type": "tool_use", "id": f"toolu_{n:03d}", "name": name, "input": tool_input}


def text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


def last_tool_results(body: dict[str, Any]) -> list[str]:
    """The text of each tool_result in the request's last user message."""
    content = body["messages"][-1]["content"]
    out = []
    for block in content if isinstance(content, list) else []:
        if block.get("type") == "tool_result":
            c = block.get("content")
            out.append(c if isinstance(c, str) else "".join(x.get("text", "") for x in c or []))
    return out


class FakeClaude:
    def __init__(self, script: Script, usage: dict[str, int] | None = None, stop_details: Any = None):
        self.script = script
        self.requests: list[dict[str, Any]] = []
        self.usage = usage or {"input_tokens": 1000, "output_tokens": 200, "cache_creation_input_tokens": 0,
                               "cache_read_input_tokens": 0}
        self.stop_details = stop_details

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        turn = len(self.requests)
        content, stop_reason = self.script(body, turn)
        message = {"id": f"msg_{turn}", "type": "message", "role": "assistant", "model": body["model"],
                   "content": content, "stop_reason": stop_reason, "stop_sequence": None,
                   "stop_details": self.stop_details if stop_reason == "refusal" else None, "usage": self.usage}
        return httpx2.Response(200, json=message)

    def client(self) -> AsyncAnthropic:
        return AsyncAnthropic(api_key="test-key", base_url="http://claude.test", max_retries=0,
                              http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(self.handler)))
