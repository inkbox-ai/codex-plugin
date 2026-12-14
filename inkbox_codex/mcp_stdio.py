"""Minimal stdio MCP server for the Inkbox tool surface."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any, Dict

try:
    from inkbox import Inkbox
except ImportError:  # pragma: no cover - surfaced through initialize/tools call
    Inkbox = None  # type: ignore

try:
    from . import __version__
    from .config import inkbox_client_kwargs
    from .tools import INBOUND_A2A_INTENTS, call_inkbox_tool, mcp_tool_list
    from .turn_authority import mcp_request
except ImportError:  # pragma: no cover - direct local import/test fallback
    from config import inkbox_client_kwargs
    from tools import INBOUND_A2A_INTENTS, call_inkbox_tool, mcp_tool_list
    from inkbox_codex.turn_authority import mcp_request

    from inkbox_codex import __version__


def _response(message_id: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


def _error(message_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": message}}


class InkboxMcpServer:
    def __init__(self) -> None:
        self.api_key = os.getenv("INKBOX_API_KEY", "")
        self.identity = os.getenv("INKBOX_IDENTITY", "")
        self.base_url = os.getenv("INKBOX_BASE_URL", "").strip()
        self._client: Any = None
        self._remote_tools = None

    def _inkbox(self) -> Any:
        if Inkbox is None:
            raise RuntimeError("inkbox SDK is not installed")
        if not self.api_key or not self.identity:
            raise RuntimeError("INKBOX_API_KEY and INKBOX_IDENTITY are required")
        if self._client is None:
            self._client = Inkbox(**inkbox_client_kwargs(self.api_key, self.base_url))
        return self._client

    async def handle(self, message: Dict[str, Any]) -> Dict[str, Any] | None:
        method = message.get("method")
        message_id = message.get("id")
        params = message.get("params") or {}

        if method == "initialize":
            return _response(
                message_id,
                {
                    "protocolVersion": params.get("protocolVersion") or "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": "inkbox-codex",
                        "version": __version__,
                    },
                },
            )

        if method == "notifications/initialized":
            return None

        if method == "ping":
            return _response(message_id, {})

        if method == "tools/list":
            configured = False
            try:
                identity = await asyncio.wait_for(
                    asyncio.to_thread(self._inkbox().get_identity, self.identity), timeout=5,
                )
                configured = getattr(identity, "whatsapp_configured", False) is True
            except Exception:
                print("WhatsApp capability lookup unavailable; listing core tools only.", file=sys.stderr)
            catalog = mcp_tool_list(whatsapp_configured=configured)
            if self.api_key and self.identity:
                if self._remote_tools is None:
                    from .remote_tools import RemoteTools
                    self._remote_tools = RemoteTools(self._inkbox(), self.identity, self.api_key)
                catalog = await self._remote_tools.refresh(catalog)
            # A scheduled run has no inbound task to complete. Trying to complete
            # one can fail the run even after a successful send.
            if os.getenv("INKBOX_SCHEDULE_JOB_ID"):
                catalog = [tool for tool in catalog if tool["name"] not in INBOUND_A2A_INTENTS]
            return _response(message_id, {"tools": catalog})

        if method == "tools/call":
            name = str(params.get("name") or "")
            args = params.get("arguments") or {}
            if self._remote_tools is None and self.api_key and self.identity:
                from .remote_tools import COMPATIBILITY_NAMES, RemoteToolError
                if name in COMPATIBILITY_NAMES:
                    raise RemoteToolError("List the current tool catalog before using a compatibility name")
            client = None if name.startswith("inkbox_schedule_") else self._inkbox()
            with mcp_request(params.get("_meta")):
                if self._remote_tools is not None and self._remote_tools.routes(name):
                    result = await self._remote_tools.call(name, args, params.get("_meta"))
                else:
                    result = await call_inkbox_tool(client, self.identity, name, args)
            return _response(message_id, result)

        return _error(message_id, -32601, f"method not found: {method}")


async def amain() -> int:
    server = InkboxMcpServer()
    loop = asyncio.get_running_loop()
    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            return 0
        try:
            message = json.loads(line)
            response = await server.handle(message)
        except Exception as exc:
            message_id = None
            if "message" in locals() and isinstance(message, dict):
                message_id = message.get("id")
            response = _error(message_id, -32000, str(exc))
        if response is not None:
            sys.stdout.write(json.dumps(response, separators=(",", ":")) + "\n")
            sys.stdout.flush()


def main() -> int:
    return asyncio.run(amain())


if __name__ == "__main__":
    raise SystemExit(main())
