"""Unit tests for the owned ACP connection seam and bearer-auth wiring."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from flowjet.core.runtime.fake import FakeRuntimeBackend
from flowjet.server.acp import FlowJetAcpServer, create_acp_router
from flowjet.server.acp.connection import FlowJetConnectionState, FlowJetRegistry
from flowjet.server.config import Settings
from flowjet.server.http.auth import verify_bearer


class _NullAgent:
    """Minimal agent: enough to build the SDK router, no protocol methods."""


def _agent_factory(_client):
    return _NullAgent()


def _router_flag(state) -> bool:
    """Read the unstable flag off the agent connection's ``MessageRouter``."""
    return state._agent_conn._conn._handler._use_unstable_protocol


def test_acp_settings_defaults() -> None:
    settings = Settings()
    assert settings.acp_unstable_protocol is True
    assert settings.acp_approval_timeout == 300.0
    assert settings.acp_session_page_size == 50


def test_acp_server_uses_flowjet_registry() -> None:
    server = FlowJetAcpServer(_agent_factory)
    assert isinstance(server.registry, FlowJetRegistry)


@pytest.mark.parametrize("flag", [True, False])
async def test_websocket_connection_router_unstable_flag(flag: bool) -> None:
    server = FlowJetAcpServer(_agent_factory, use_unstable_protocol=flag)
    state = server.create_websocket_connection()
    assert isinstance(state, FlowJetConnectionState)
    assert _router_flag(state) is flag
    await server.registry.close_all()


@pytest.mark.parametrize("flag", [True, False])
async def test_http_connection_router_unstable_flag(flag: bool) -> None:
    server = FlowJetAcpServer(_agent_factory, use_unstable_protocol=flag)
    state = server.registry.create(_agent_factory)
    assert isinstance(state, FlowJetConnectionState)
    assert _router_flag(state) is flag
    await server.registry.close_all()


@pytest.mark.parametrize(
    ("authorization", "expected", "ok"),
    [
        (None, None, True),
        ("Bearer secret", None, True),
        ("Bearer secret", "secret", True),
        ("Bearer  secret  ", "secret", True),
        (None, "secret", False),
        ("secret", "secret", False),
        ("Basic secret", "secret", False),
        ("Bearer wrong", "secret", False),
        ("Bearer ", "secret", False),
    ],
)
def test_verify_bearer(authorization: str | None, expected: str | None, ok: bool) -> None:
    assert verify_bearer(authorization, expected) is ok


@pytest.mark.parametrize(
    "headers",
    [{}, {"authorization": "Bearer wrong"}, {"authorization": "secret"}],
)
def test_acp_router_rejects_unauthenticated_upgrade(headers: dict[str, str]) -> None:
    app = FastAPI()
    app.include_router(create_acp_router(FlowJetAcpServer(_agent_factory), api_key="secret"))
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect("/acp", headers=headers):
                pass
    # Closed before accept (a real ASGI server answers the upgrade with 403),
    # so the SDK never sees ``initialize``.
    assert exc_info.value.code == 1008


def test_create_app_wires_acp_bearer_auth() -> None:
    # Imported here so the rest of this module stays collectable while
    # ``build_acp_agent_factory`` is being rewritten by the owner of agent.py.
    from flowjet.server.http.app import create_app

    app = create_app(
        settings=Settings(api_key="secret", models="default"),
        backend=FakeRuntimeBackend(models=["default"]),
        session_store=None,
    )
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect("/acp"):
                pass
        assert exc_info.value.code == 1008
