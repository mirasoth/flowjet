"""Owned ACP WebSocket connection seam.

ACP SDK 1.x removed ``acp.http.server.ConnectionState`` / ``ConnectionRegistry``
and ``acp.ws.server.handle_asgi_websocket``.  The SDK's WebSocket handler builds
an ``AgentSideConnection`` with the default (stable) router, which hides the
unstable ACP methods from clients.  Flowjet toggles that flag from the operator
setting ``FLOWJET_ACP_UNSTABLE_PROTOCOL``, so we own this small construction seam
and let the SDK own JSON-RPC routing and the connection loop.
"""

from __future__ import annotations

import contextlib
import json
import logging
import uuid
from typing import TYPE_CHECKING, Any

from acp.agent.connection import AgentSideConnection
from acp.exceptions import RequestError
from acp.http.protocol import CONNECTION_ID_HEADER
from starlette.websockets import WebSocketDisconnect, WebSocketState

try:
    # ACP SDK 1.x ships these helpers, but the private module does not exist in
    # 0.12.x.  Fall back to equivalent implementations built on public APIs so
    # FlowJet works with either version.
    from acp._jsonrpc import decode_message, error_response
except ModuleNotFoundError as exc:
    if exc.name != "acp._jsonrpc":
        raise

    def decode_message(payload: str | bytes) -> dict[str, Any] | None:
        """Decode one text frame; return None for unsupported non-empty batches."""
        try:
            message = json.loads(payload)
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise RequestError.parse_error() from error
        if isinstance(message, dict) and message:
            return message
        if isinstance(message, list) and message:
            return None
        raise RequestError.invalid_request()

    def error_response(error: RequestError) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": None, "error": error.to_error_obj()}


if TYPE_CHECKING:
    from starlette.websockets import WebSocket

__all__ = ["FlowJetAcpServer", "FlowJetConnectionState", "FlowJetRegistry"]

logger = logging.getLogger(__name__)


class _NullTransport:
    """Idle transport for connections constructed without a WebSocket."""

    async def send(self, message: dict[str, Any]) -> None:
        return None

    async def receive(self) -> dict[str, Any] | None:
        return None

    async def close(self) -> None:
        return None


class _WebSocketTransport:
    """Adapt a Starlette WebSocket to the SDK's message-level Transport protocol."""

    def __init__(self, websocket: WebSocket) -> None:
        self._ws = websocket
        self._warned_binary = False

    async def send(self, message: dict[str, Any]) -> None:
        if self._ws.client_state == WebSocketState.DISCONNECTED:
            raise ConnectionError("Transport closed")
        await self._ws.send_json(message)

    async def receive(self) -> dict[str, Any] | None:
        while self._ws.client_state != WebSocketState.DISCONNECTED:
            event = await self._ws.receive()
            if event["type"] == "websocket.disconnect":
                return None
            if event.get("text") is None:
                if event.get("bytes") is not None and not self._warned_binary:
                    self._warned_binary = True
                    logger.warning("Ignoring binary WebSocket frame; ACP messages must be text")
                continue
            try:
                message = decode_message(event["text"])
                if message is not None:
                    return message
            except RequestError as error:
                # A failed write must not discard valid messages buffered by ASGI.
                if self._ws.application_state == WebSocketState.CONNECTED:
                    with contextlib.suppress(WebSocketDisconnect):
                        await self.send(error_response(error))
        return None

    async def close(self) -> None:
        if self._ws.client_state == self._ws.application_state == WebSocketState.CONNECTED:
            await self._ws.close()


class FlowJetConnectionState:
    """One ACP connection whose agent router honours the unstable-protocol flag."""

    def __init__(
        self,
        connection_id: str,
        agent_factory: Any,
        transport: Any | None = None,
        *,
        use_unstable_protocol: bool = True,
    ) -> None:
        self.connection_id = connection_id
        stream: Any = transport if transport is not None else _NullTransport()
        self._agent_conn = AgentSideConnection(
            agent_factory,
            stream,
            listening=False,
            use_unstable_protocol=use_unstable_protocol,
        )

    async def listen(self) -> None:
        await self._agent_conn.listen()

    async def close(self) -> None:
        await self._agent_conn.close()


class FlowJetRegistry:
    """Registry that mints :class:`FlowJetConnectionState` instances."""

    def __init__(self, *, use_unstable_protocol: bool = True) -> None:
        self._connections: dict[str, FlowJetConnectionState] = {}
        self.use_unstable_protocol = use_unstable_protocol

    def create(
        self,
        agent_factory: Any,
        *,
        connection_id: str | None = None,
        websocket: WebSocket | None = None,
    ) -> FlowJetConnectionState:
        cid = connection_id or uuid.uuid4().hex
        transport = _WebSocketTransport(websocket) if websocket is not None else None
        state = FlowJetConnectionState(
            cid,
            agent_factory,
            transport,
            use_unstable_protocol=self.use_unstable_protocol,
        )
        self._connections[cid] = state
        return state

    def discard(self, state: FlowJetConnectionState) -> None:
        self._connections.pop(state.connection_id, None)

    async def close_all(self) -> None:
        states = list(self._connections.values())
        self._connections.clear()
        for state in states:
            with contextlib.suppress(Exception):
                await state.close()


class FlowJetAcpServer:
    """WebSocket ACP server backed by :class:`FlowJetRegistry`."""

    def __init__(self, agent_factory: Any, *, use_unstable_protocol: bool = True) -> None:
        self._agent_factory = agent_factory
        self.registry = FlowJetRegistry(use_unstable_protocol=use_unstable_protocol)

    async def handle_websocket(self, websocket: WebSocket) -> None:
        """Run one agent for the lifetime of the socket; disconnect cancels its work."""
        connection_id = uuid.uuid4().hex
        await websocket.accept(
            headers=[(CONNECTION_ID_HEADER.lower().encode(), connection_id.encode())]
        )
        state = self.registry.create(
            self._agent_factory,
            connection_id=connection_id,
            websocket=websocket,
        )
        try:
            await state.listen()
        finally:
            await state.close()
            self.registry.discard(state)
