"""Owned ACP connection construction seam.

The SDK's :class:`acp.http.server.AcpServer` builds its
:class:`~acp.http.server.ConnectionState` with the default (stable) protocol,
which hides the unstable ACP methods from clients.  Flowjet needs to toggle that
flag from the operator setting ``FLOWJET_ACP_UNSTABLE_PROTOCOL``, so we own the
tiny construction seam: mirror the SDK's state/registry/server setup, but pass
``use_unstable_protocol`` through to :class:`AgentSideConnection`.  Routing and
the WebSocket/POST handlers stay entirely in the SDK.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from acp.agent.connection import AgentSideConnection
from acp.http.server import (
    AcpServer,
    ConnectionRegistry,
    ConnectionState,
    OutboundStream,
    memory_transport_pair,
)

__all__ = ["FlowJetAcpServer", "FlowJetConnectionState", "FlowJetRegistry"]


class FlowJetConnectionState(ConnectionState):
    """``ConnectionState`` whose agent router honours the unstable-protocol flag."""

    def __init__(
        self,
        connection_id: str,
        agent_factory: Any,
        *,
        multiplex: bool = False,
        use_unstable_protocol: bool = True,
    ) -> None:
        # Mirrors ``acp.http.server.ConnectionState.__init__`` so the pump,
        # streams and waiters stay wire-compatible with the SDK; the only
        # difference is the flag handed to ``AgentSideConnection``.
        self.connection_id = connection_id
        server_side, pump_side = memory_transport_pair()
        self._pump_side = pump_side
        self._agent_conn = AgentSideConnection(
            agent_factory,
            server_side,
            listening=True,
            use_unstable_protocol=use_unstable_protocol,
        )
        self.connection_stream = OutboundStream()
        self.session_streams: dict[str, OutboundStream] = {}
        self._multiplex: OutboundStream | None = OutboundStream() if multiplex else None
        self._pending_routes: dict[str, str] = {}
        self._response_waiters: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._pump_task: asyncio.Task[None] | None = None


class FlowJetRegistry(ConnectionRegistry):
    """Registry that mints :class:`FlowJetConnectionState` instances."""

    def __init__(self, *, use_unstable_protocol: bool = True) -> None:
        super().__init__()
        self._use_unstable_protocol = use_unstable_protocol

    def create(self, agent_factory: Any) -> ConnectionState:
        connection_id = uuid.uuid4().hex
        state = FlowJetConnectionState(
            connection_id,
            agent_factory,
            use_unstable_protocol=self._use_unstable_protocol,
        )
        state.start()
        self._connections[connection_id] = state
        return state

    def create_multiplex(self, agent_factory: Any) -> ConnectionState:
        connection_id = uuid.uuid4().hex
        state = FlowJetConnectionState(
            connection_id,
            agent_factory,
            multiplex=True,
            use_unstable_protocol=self._use_unstable_protocol,
        )
        state.start()
        self._connections[connection_id] = state
        return state


class FlowJetAcpServer(AcpServer):
    """``AcpServer`` backed by :class:`FlowJetRegistry`."""

    def __init__(self, agent_factory: Any, *, use_unstable_protocol: bool = True) -> None:
        self._agent_factory = agent_factory
        self._registry = FlowJetRegistry(use_unstable_protocol=use_unstable_protocol)
