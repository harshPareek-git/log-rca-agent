"""The agent's view of the code graph: a client of the RCA-26 MCP server.

By default the server runs in-process (same tools, same audit log, no network hop); set
`MCP_URL` (and `MCP_TOKEN`) to use a remote one over streamable HTTP instead.

    async with connect_code_graph(settings, session_factory, driver) as graph:
        await graph.call("read_source", {"repo": "shop", "symbol": "charge_card"})
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from neo4j import AsyncDriver
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from rca.agent.evidence import ToolError
from rca.config import Settings


class CodeGraph:
    """Calls MCP tools; a tool error becomes a ToolError the model can read."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def call(self, tool: str, args: dict[str, Any]) -> Any:
        result = await self._client.call_tool(tool, {k: v for k, v in args.items() if v is not None})
        text = "".join(getattr(c, "text", "") for c in result.content or [])
        if result.is_error:
            raise ToolError(text.removeprefix(f"Error executing tool {tool}: ") or f"{tool} failed")
        data = result.structured_content
        if isinstance(data, dict) and set(data) == {"result"}:
            return data["result"]  # lists and scalars are wrapped
        if data is not None:
            return data
        try:
            return json.loads(text)
        except ValueError:
            return text


@asynccontextmanager
async def connect_code_graph(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                             driver: AsyncDriver) -> AsyncIterator[CodeGraph]:
    target: Any
    http: httpx2.AsyncClient | None = None
    if settings.mcp_url:
        headers = {}
        if settings.mcp_token is not None:
            headers["Authorization"] = f"Bearer {settings.mcp_token.get_secret_value()}"
        http = httpx2.AsyncClient(headers=headers, timeout=60)
        target = streamable_http_client(settings.mcp_url, http_client=http)
    else:
        from rca.graph.embeddings import make_embedder
        from rca.mcp_server import AUDIT_FILE, Audit, build_server

        target = build_server(session_factory, driver, settings, make_embedder(settings), Audit(AUDIT_FILE))
    try:
        async with Client(target) as client:
            yield CodeGraph(client)
    finally:
        if http is not None:
            await http.aclose()
