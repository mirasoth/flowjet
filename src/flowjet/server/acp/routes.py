"""FastAPI WebSocket route exposing the ACP server at ``/acp``.

Mounts a :class:`~flowjet.server.acp.connection.FlowJetAcpServer` whose agent
factory bridges to the flowjet ``RuntimeBackend``.  Other ACP clients connect via
``ws://host:port/acp`` and drive the same nano-backed runtime used by the
OpenAI-compatible Responses API.

The route is a thin bridge: on WebSocket upgrade it delegates to the owned
connection seam, which pumps JSON-RPC text frames both directions and tears the
connection down on disconnect.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import APIRouter, WebSocket

if TYPE_CHECKING:
    from flowjet.server.acp.connection import FlowJetAcpServer

__all__ = ["create_acp_router"]


def create_acp_router(acp_server: FlowJetAcpServer, *, api_key: str | None = None) -> APIRouter:
    """Build a FastAPI router with the ``/acp`` WebSocket endpoint."""

    router = APIRouter(tags=["acp"])

    @router.websocket("/acp")
    async def acp_websocket(websocket: WebSocket) -> None:
        """Bridge a WebSocket connection to the ACP server.

        The owned connection seam drives the SDK's JSON-RPC frame pump over the
        Starlette/FastAPI WebSocket.
        """
        # Lazy: ``flowjet.server.http.__init__`` imports the app, so importing
        # the auth module at package-import time closes an import cycle.
        from flowjet.server.http.auth import verify_bearer

        # Reject unauthenticated upgrades before the SDK sees any JSON-RPC
        # frame (in particular before ``initialize``). Closing before accept
        # makes the ASGI server deny the upgrade with HTTP 403 (Starlette's
        # TestClient surfaces it as a 1008 WebSocketDisconnect).
        if api_key and not verify_bearer(websocket.headers.get("authorization"), api_key):
            await websocket.close(code=1008)
            return

        await acp_server.handle_websocket(websocket)

    return router
