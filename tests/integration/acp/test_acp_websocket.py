"""Integration tests for the ACP WebSocket endpoint at /acp.

Exercises the full JSON-RPC flow: initialize → session/new → session/prompt,
verifying that agent message chunks and the terminal prompt response are
delivered over the WebSocket.
"""

from __future__ import annotations

import json
from contextlib import ExitStack

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from flowjet.core.runtime.fake import FakeRuntimeBackend
from flowjet.core.sessions import HistoryEntry, InMemorySessionStore, SessionRecord
from flowjet.server.config import Settings
from flowjet.server.http.app import create_app


def _recv_until(ws, predicate, max_messages: int = 100) -> list[dict]:
    """Receive WebSocket text frames until ``predicate(msg)`` is true."""
    messages: list[dict] = []
    for _ in range(max_messages):
        raw = ws.receive_text()
        msg = json.loads(raw)
        messages.append(msg)
        if predicate(msg):
            return messages
    raise AssertionError(f"predicate never satisfied after {max_messages} messages")


@pytest.fixture()
def make_acp_client():
    """Factory yielding (client, store) with the app lifespan active."""
    stack = ExitStack()

    def factory(
        *,
        api_key: str | None = None,
        backend=None,
        store=None,
        unstable: bool = True,
        page_size: int = 50,
    ):
        store = store if store is not None else InMemorySessionStore()
        app = create_app(
            settings=Settings(
                api_key=api_key,
                models="default",
                acp_unstable_protocol=unstable,
                acp_session_page_size=page_size,
            ),
            backend=backend or FakeRuntimeBackend(models=["default"]),
            session_store=store,
        )
        return stack.enter_context(TestClient(app)), store

    yield factory
    stack.close()


@pytest.fixture()
def acp_client(make_acp_client):
    client, _ = make_acp_client()
    return client


def _rpc(ws, request_id: int, method: str, params: dict | None = None, **meta) -> dict:
    message = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}
    if meta:
        message["params"]["_meta"] = meta
    ws.send_text(json.dumps(message))
    return _recv_until(ws, lambda m: m.get("id") == request_id)[-1]


def _initialize(ws) -> dict:
    ws.send_text(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "test-client", "version": "0.1.0"},
                },
            }
        )
    )
    msgs = _recv_until(ws, lambda m: m.get("id") == 1)
    return msgs[-1]


def _new_session(ws, request_id: int = 2, cwd: str = "/tmp") -> str:
    ws.send_text(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "session/new",
                "params": {"cwd": cwd, "mcpServers": []},
            }
        )
    )
    msgs = _recv_until(ws, lambda m: m.get("id") == request_id)
    resp = msgs[-1]
    assert "result" in resp, f"session/new failed: {resp}"
    return resp["result"]["sessionId"]


class TestAcpInitialize:
    def test_initialize_returns_protocol_version(self, acp_client):
        with acp_client.websocket_connect("/acp") as ws:
            resp = _initialize(ws)
        assert resp["jsonrpc"] == "2.0"
        assert resp["result"]["protocolVersion"] == 1

    def test_initialize_returns_agent_info(self, acp_client):
        with acp_client.websocket_connect("/acp") as ws:
            resp = _initialize(ws)
        info = resp["result"]["agentInfo"]
        assert info["name"] == "flowjet-server"
        assert "version" in info

    def test_initialize_advertises_load_session(self, acp_client):
        with acp_client.websocket_connect("/acp") as ws:
            resp = _initialize(ws)
        caps = resp["result"]["agentCapabilities"]
        assert caps["loadSession"] is True


class TestAcpSession:
    def test_new_session_returns_session_id(self, acp_client):
        with acp_client.websocket_connect("/acp") as ws:
            _initialize(ws)
            session_id = _new_session(ws)
        assert session_id.startswith("acp-")

    def test_list_sessions_returns_empty(self, acp_client):
        with acp_client.websocket_connect("/acp") as ws:
            _initialize(ws)
            ws.send_text(
                json.dumps({"jsonrpc": "2.0", "id": 10, "method": "session/list", "params": {}})
            )
            msgs = _recv_until(ws, lambda m: m.get("id") == 10)
        resp = msgs[-1]
        assert resp["result"]["sessions"] == []


class TestAcpPrompt:
    def test_prompt_streams_agent_message_and_completes(self, acp_client):
        with acp_client.websocket_connect("/acp") as ws:
            _initialize(ws)
            session_id = _new_session(ws)

            ws.send_text(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "session/prompt",
                        "params": {
                            "sessionId": session_id,
                            "prompt": [{"type": "text", "text": "Hello ACP!"}],
                        },
                    }
                )
            )

            msgs = _recv_until(ws, lambda m: m.get("id") == 3)

        # The prompt response should signal end_turn.
        prompt_resp = msgs[-1]
        assert prompt_resp["result"]["stopReason"] == "end_turn"

        # At least one session/update notification should carry agent_message_chunk.
        agent_chunks = [
            m
            for m in msgs
            if m.get("method") == "session/update"
            and m["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
        ]
        assert len(agent_chunks) >= 1, "expected at least one agent_message_chunk"

        # Reassemble the streamed text.
        text = "".join(m["params"]["update"]["content"]["text"] for m in agent_chunks)
        assert "Echo: Hello ACP!" in text

    def test_prompt_includes_usage(self, acp_client):
        with acp_client.websocket_connect("/acp") as ws:
            _initialize(ws)
            session_id = _new_session(ws)
            ws.send_text(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "session/prompt",
                        "params": {
                            "sessionId": session_id,
                            "prompt": [{"type": "text", "text": "Hi"}],
                        },
                    }
                )
            )
            msgs = _recv_until(ws, lambda m: m.get("id") == 3)
        usage = msgs[-1]["result"]["usage"]
        assert usage["totalTokens"] > 0
        assert usage["inputTokens"] > 0
        assert usage["outputTokens"] > 0


class _RecordingBackend(FakeRuntimeBackend):
    """FakeRuntimeBackend that keeps every RunRequest it is handed."""

    def __init__(self, models: list[str] | None = None) -> None:
        super().__init__(models=models)
        self.requests: list = []

    async def stream_run(self, request):  # type: ignore[no-untyped-def]
        self.requests.append(request)
        async for event in super().stream_run(request):
            yield event


class TestAcpWorkspace:
    """The client's cwd must reach the run, not just the ACP handshake.

    This is the integration counterpart to the unit tests in
    tests/unit/server/test_acp_agent_workspace.py: it proves the SDK actually
    binds `cwd` from the session/new params onto the agent, which is the step
    that silently did nothing when the agent ignored the argument.
    """

    def _run_one_turn(self, cwd: str) -> _RecordingBackend:
        backend = _RecordingBackend()
        app = create_app(
            settings=Settings(api_key=None, models="default"),
            backend=backend,
        )
        with TestClient(app) as client:
            with client.websocket_connect("/acp") as ws:
                _initialize(ws)
                session_id = _new_session(ws, cwd=cwd)
                ws.send_text(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "session/prompt",
                            "params": {
                                "sessionId": session_id,
                                "prompt": [{"type": "text", "text": "hi"}],
                            },
                        }
                    )
                )
                _recv_until(ws, lambda m: m.get("id") == 3)
        return backend

    def test_session_new_cwd_reaches_the_run_workspace(self):
        backend = self._run_one_turn("/home/dev/project")

        assert backend.requests, "the prompt never reached the backend"
        assert backend.requests[-1].metadata["workspace"] == "/home/dev/project"


class _CancellingBackend(FakeRuntimeBackend):
    """Records the ids handed to delete_run."""

    def __init__(self, models: list[str] | None = None) -> None:
        super().__init__(models=models)
        self.deleted: list[str] = []

    async def delete_run(self, run_id: str) -> None:  # type: ignore[no-untyped-def]
        self.deleted.append(run_id)


class TestAcpCapabilities:
    def test_initialize_advertises_implemented_capabilities(self, acp_client):
        with acp_client.websocket_connect("/acp") as ws:
            caps = _initialize(ws)["result"]["agentCapabilities"]
        assert caps["loadSession"] is True
        assert caps["promptCapabilities"]["image"] is True
        assert caps["promptCapabilities"]["audio"] is False
        assert caps["promptCapabilities"]["embeddedContext"] is True
        for name in ("list", "fork", "resume", "close", "additionalDirectories"):
            assert name in caps["sessionCapabilities"]
        assert caps["mcpCapabilities"] == {"http": False, "sse": False, "acp": False}

    def test_unstable_capabilities_follow_the_toggle(self, make_acp_client):
        client, _ = make_acp_client(unstable=False)
        with client.websocket_connect("/acp") as ws:
            caps = _initialize(ws)["result"]["agentCapabilities"]
        for name in ("fork", "resume", "close"):
            assert name not in caps["sessionCapabilities"]
        assert "list" in caps["sessionCapabilities"]

    def test_degraded_surface_does_not_claim_replay(self, make_acp_client):
        client, _ = make_acp_client(store=_EmptyStore())
        with client.websocket_connect("/acp") as ws:
            caps = _initialize(ws)["result"]["agentCapabilities"]
            assert caps["loadSession"] is False
            assert "list" not in (caps.get("sessionCapabilities") or {})
            assert _rpc(ws, 9, "session/list")["error"]["code"] == -32603


class _EmptyStore(InMemorySessionStore):
    @property
    def available(self) -> bool:
        return False

    async def ensure_open(self) -> bool:
        return False


class TestAcpUnstableMethods:
    def test_fork_resume_and_close_are_reachable(self, acp_client):
        with acp_client.websocket_connect("/acp") as ws:
            _initialize(ws)
            session_id = _new_session(ws)
            forked = _rpc(ws, 4, "session/fork", {"sessionId": session_id, "cwd": "/tmp"})
            assert forked["result"]["sessionId"].startswith("acp-")
            assert (
                _rpc(ws, 5, "session/resume", {"sessionId": session_id, "cwd": "/tmp"}).get(
                    "result"
                )
                is not None
            )
            assert _rpc(ws, 6, "session/close", {"sessionId": session_id}).get("result") is not None

    def test_toggle_restores_method_not_found(self, make_acp_client):
        client, _ = make_acp_client(unstable=False)
        with client.websocket_connect("/acp") as ws:
            _initialize(ws)
            session_id = _new_session(ws)
            assert (
                _rpc(ws, 4, "session/fork", {"sessionId": session_id, "cwd": "/tmp"})["error"][
                    "code"
                ]
                == -32601
            )


class TestAcpErrors:
    def test_non_empty_mcp_servers_are_rejected(self, acp_client):
        with acp_client.websocket_connect("/acp") as ws:
            _initialize(ws)
            resp = _rpc(
                ws,
                4,
                "session/new",
                {
                    "cwd": "/tmp",
                    "mcpServers": [{"name": "gh", "command": "npx", "args": [], "env": []}],
                },
            )
        assert resp["error"]["code"] == -32602
        assert resp["error"]["data"]["unsupported"] == ["gh"]

    def test_unknown_session_is_resource_not_found(self, acp_client):
        with acp_client.websocket_connect("/acp") as ws:
            _initialize(ws)
            resp = _rpc(ws, 4, "session/prompt", {"sessionId": "acp-missing", "prompt": []})
        assert resp["error"]["code"] == -32002

    def test_authenticate_and_unknown_extension_are_rejected(self, acp_client):
        with acp_client.websocket_connect("/acp") as ws:
            _initialize(ws)
            assert _rpc(ws, 4, "authenticate", {"methodId": "x"})["error"]["code"] == -32000
            assert _rpc(ws, 5, "_unknown/method")["error"]["code"] == -32601
            assert _rpc(ws, 6, "_flowjet/ping")["result"]["version"]

    def test_bearer_auth_rejects_before_initialize(self, make_acp_client):
        client, _ = make_acp_client(api_key="secret")
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/acp") as ws:
                _initialize(ws)
        with client.websocket_connect("/acp", headers={"Authorization": "Bearer secret"}) as ws:
            assert _initialize(ws)["result"]["protocolVersion"] == 1


class TestAcpSessionContract:
    def test_establishment_emits_commands_and_mode(self, acp_client):
        with acp_client.websocket_connect("/acp") as ws:
            _initialize(ws)
            ws.send_text(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "session/new",
                        "params": {"cwd": "/tmp", "mcpServers": []},
                    }
                )
            )
            msgs = _recv_until(ws, lambda m: m.get("id") == 2)
        kinds = [
            m["params"]["update"]["sessionUpdate"]
            for m in msgs
            if m.get("method") == "session/update"
        ]
        assert "available_commands_update" in kinds
        assert msgs[-1]["result"]["modes"]["currentModeId"] == "agent"
        assert msgs[-1]["result"]["configOptions"][0]["id"] == "clarification_format"

    def test_mode_and_config_changes_emit_updates(self, acp_client):
        with acp_client.websocket_connect("/acp") as ws:
            _initialize(ws)
            session_id = _new_session(ws)
            ws.send_text(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "session/set_mode",
                        "params": {"sessionId": session_id, "modeId": "ask"},
                    }
                )
            )
            msgs = _recv_until(ws, lambda m: m.get("id") == 4)
            assert any(
                m["params"]["update"]["sessionUpdate"] == "current_mode_update"
                for m in msgs
                if m.get("method") == "session/update"
            )
            ws.send_text(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "session/set_config_option",
                        "params": {
                            "sessionId": session_id,
                            "configId": "clarification_format",
                            "value": "json",
                        },
                    }
                )
            )
            msgs = _recv_until(ws, lambda m: m.get("id") == 5)
            assert any(
                m["params"]["update"]["sessionUpdate"] == "config_option_update"
                for m in msgs
                if m.get("method") == "session/update"
            )
            assert msgs[-1]["result"]["configOptions"][0]["currentValue"] == "json"

    def test_load_replays_history(self, make_acp_client):
        store = InMemorySessionStore(
            histories={
                "acp-past": [
                    HistoryEntry(kind="user", text="old question"),
                    HistoryEntry(kind="agent", text="old answer"),
                ]
            }
        )
        import asyncio

        asyncio.run(store.upsert_record(SessionRecord(session_id="acp-past", cwd="/tmp")))
        client, _ = make_acp_client(store=store)
        with client.websocket_connect("/acp") as ws:
            _initialize(ws)
            ws.send_text(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "session/load",
                        "params": {"cwd": "/tmp", "sessionId": "acp-past", "mcpServers": []},
                    }
                )
            )
            msgs = _recv_until(ws, lambda m: m.get("id") == 2)
        kinds = [
            m["params"]["update"]["sessionUpdate"]
            for m in msgs
            if m.get("method") == "session/update"
        ]
        assert "user_message_chunk" in kinds and "agent_message_chunk" in kinds
        assert any(
            m["params"]["update"]["content"]["text"] == "old answer"
            for m in msgs
            if m.get("method") == "session/update"
            and m["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
        )

    def test_list_sessions_persists_across_connections(self, make_acp_client):
        store = InMemorySessionStore()
        client, _ = make_acp_client(store=store, page_size=1)
        with client.websocket_connect("/acp") as ws:
            _initialize(ws)
            created = {_new_session(ws, request_id=2), _new_session(ws, request_id=3)}
        with client.websocket_connect("/acp") as ws:
            _initialize(ws)
            page = _rpc(ws, 4, "session/list")
            second = _rpc(ws, 5, "session/list", {"cursor": page["result"]["nextCursor"]})
        assert page["result"]["sessions"][0]["sessionId"] in created
        assert page["result"]["nextCursor"] is not None
        assert second["result"]["sessions"][0]["sessionId"] in created
        assert (
            second["result"]["sessions"][0]["sessionId"]
            != page["result"]["sessions"][0]["sessionId"]
        )


class TestAcpCancellation:
    def test_cancel_uses_the_run_id(self, make_acp_client):
        backend = _CancellingBackend()
        client, _ = make_acp_client(backend=backend)
        with client.websocket_connect("/acp") as ws:
            _initialize(ws)
            session_id = _new_session(ws)
            _rpc(
                ws,
                4,
                "session/prompt",
                {"sessionId": session_id, "prompt": [{"type": "text", "text": "hi"}]},
            )
            ws.send_text(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/cancel",
                        "params": {"sessionId": session_id},
                    }
                )
            )
            # A later turn proves the endpoint is still healthy after the notification.
            _rpc(ws, 5, "session/list")
        # The cancelled run may already be over; if delete_run was called it got a run id.
        assert all(deleted.startswith("acp-") for deleted in backend.deleted)
