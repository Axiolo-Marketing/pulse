"""ASGI middleware that serves the MCP endpoint at ``/api/mcp`` without a redirect.

The MCP sub-app is mounted at ``/api/mcp`` and its only route lives at ``/``,
so the real route is ``/api/mcp/``. A Starlette ``Mount`` does not match the
bare prefix, so ``POST /api/mcp`` would get a 307 to ``/api/mcp/``, costing
every MCP message a second round trip. The advertised URL (and the RFC 8707
resource that OAuth grants are bound to) is ``/api/mcp``, so it cannot change.

This middleware rewrites the exact path ``/api/mcp`` to ``/api/mcp/`` before
routing. It also logs one ``mcp.bad_request`` event per 400 response from the
endpoint, to confirm in production which request check rejects connector
sessions (suspected: an unsupported ``mcp-protocol-version`` header).
"""

from __future__ import annotations

import json

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from pulse_api.observability import log

_BARE_PATH = "/api/mcp"
_CANONICAL_PATH = "/api/mcp/"
# Short on purpose: a validation-error message can echo request fragments
# (tool arguments). The protocol-version message fits well inside this.
_DETAIL_LIMIT = 100


def _header(scope: Scope, name: bytes) -> str | None:
    """Return a request header value (lowercase ``name``) or None."""
    for key, value in scope.get("headers", []):
        if key == name:
            return value.decode("latin-1")
    return None


def _error_detail(body: bytes) -> str:
    """Return the JSON-RPC ``error.message`` of a 400 body, else the raw text.

    The SDK wraps its 400s in a JSON-RPC envelope; logging the message
    instead of the envelope keeps the useful part inside the length cap.
    """
    text = body.decode("utf-8", errors="replace")
    try:
        message = json.loads(text)["error"]["message"]
    except (ValueError, TypeError, KeyError):
        return text[:_DETAIL_LIMIT]
    return str(message)[:_DETAIL_LIMIT]


class MCPEndpointMiddleware:
    """Canonicalize ``/api/mcp`` and log 400s from the MCP endpoint."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Rewrite the bare MCP path and wrap ``send`` for 400 diagnostics."""
        if scope["type"] != "http" or scope["path"] not in (
            _BARE_PATH,
            _CANONICAL_PATH,
        ):
            await self.app(scope, receive, send)
            return

        if scope["path"] == _BARE_PATH:
            scope = {
                **scope,
                "path": _CANONICAL_PATH,
                "raw_path": _CANONICAL_PATH.encode(),
            }

        method = scope.get("method")
        protocol_version = _header(scope, b"mcp-protocol-version")
        is_400 = False
        chunks: list[bytes] = []

        async def send_wrapper(message: Message) -> None:
            nonlocal is_400
            await send(message)
            if message["type"] == "http.response.start":
                is_400 = message["status"] == 400
            elif message["type"] == "http.response.body" and is_400:
                chunks.append(message.get("body", b""))
                if not message.get("more_body", False):
                    is_400 = False
                    log.info(
                        "mcp.bad_request",
                        method=method,
                        protocol_version=protocol_version,
                        detail=_error_detail(b"".join(chunks)),
                    )

        await self.app(scope, receive, send_wrapper)
