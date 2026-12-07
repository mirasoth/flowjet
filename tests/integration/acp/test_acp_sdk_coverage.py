"""Comprehensive ACP SDK coverage for the flowjet-server WebSocket endpoint.

Unlike ``test_acp_websocket.py`` (raw JSON-RPC frames), every request here goes
through the official ``agent-client-protocol`` client: ``connect_to_agent`` +
``create_websocket_stream`` against a real uvicorn process.  The suite drives
all agent-side ACP methods advertised by flowjet, plus the capability,
degradation, clarification, approval, cancellation and error paths that the
agent projects onto those methods.

Run standalone::

    .venv/bin/python -m pytest tests/integration/acp/test_acp_sdk_coverage.py -q
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import uvicorn
from acp import (
    PROTOCOL_VERSION,
    AcceptElicitationResponse,
    ElicitationCapabilities,
    ElicitationFormCapabilities,
    RequestError,
    connect_to_agent,
)
from acp.schema import (
    AcpMcpServer,
    AllowedOutcome,
    AudioContentBlock,
    BlobResourceContents,
    ClientCapabilities,
    DeniedOutcome,
    ImageContentBlock,
    Implementation,
    RequestPermissionResponse,
    ResourceContentBlock,
)
from acp.ws.client import create_websocket_stream

from flowjet.core.events import (
    InterruptWaiting,
    Narration,
    OutputTextDelta,
    Progress,
    RunCompleted,
    RunFailed,
    RunStarted,
    ToolCompleted,
    ToolStarted,
    UsageInfo,
)
from flowjet.core.runtime.fake import FakeRuntimeBackend
from flowjet.core.sessions import HistoryEntry, InMemorySessionStore, SessionRecord
from flowjet.server.acp.agent import FlowJetAcpAgent, _extract_prompt_text
from flowjet.server.acp.connection import FlowJetConnectionState, FlowJetRegistry
from flowjet.server.acp.helpers import embedded_text_resource, resource_block, text_block
from flowjet.server.acp.session import SessionRegistry
from flowjet.server.config import Settings
from flowjet.server.http.app import create_app

pytestmark = pytest.mark.filterwarnings("ignore:Using `ClientSideConnection` directly")


# --------------------------------------------------------------------------- #
# Server harness
# --------------------------------------------------------------------------- #


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class LiveServer:
    """Real uvicorn server in a daemon thread (SDK needs a real WebSocket)."""

    def __init__(self, app: Any) -> None:
        self.port = _free_port()
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=self.port,
            log_level="error",
            access_log=False,
        )
        self.server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self.server.run, name="acp-sdk-uvicorn", daemon=True)

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/acp"

    def start(self, timeout: float = 10.0) -> None:
        self._thread.start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.server.started:
                try:
                    if (
                        httpx.get(f"http://127.0.0.1:{self.port}/health", timeout=0.5).status_code
                        == 200
                    ):
                        return
                except httpx.HTTPError:
                    pass
            time.sleep(0.02)
        raise RuntimeError("ACP SDK test server failed to start")

    def stop(self) -> None:
        self.server.should_exit = True
        self._thread.join(timeout=5)


@dataclass
class Env:
    server: LiveServer
    backend: Any
    store: Any
    api_key: str | None

    @property
    def ws_url(self) -> str:
        return self.server.ws_url


@pytest.fixture
def sdk_env() -> Iterator[Callable[..., Env]]:
    """Factory for isolated live servers, each with its own backend and store."""
    servers: list[LiveServer] = []

    def make(
        *,
        backend: Any = None,
        store: Any = None,
        no_store: bool = False,
        api_key: str | None = None,
        unstable: bool = True,
        page_size: int = 50,
        clarification_format: str = "markdown",
        approval_timeout: float = 30.0,
    ) -> Env:
        backend = backend if backend is not None else FakeRuntimeBackend(models=["default"])
        store = None if no_store else (store if store is not None else InMemorySessionStore())
        settings = Settings(
            api_key=api_key,
            models="default",
            acp_unstable_protocol=unstable,
            acp_session_page_size=page_size,
            clarification_format=clarification_format,  # type: ignore[arg-type]
            acp_approval_timeout=approval_timeout,
        )
        app = create_app(settings=settings, backend=backend, session_store=store)
        server = LiveServer(app)
        server.start()
        servers.append(server)
        return Env(server=server, backend=backend, store=store, api_key=api_key)

    yield make
    for server in servers:
        server.stop()


# --------------------------------------------------------------------------- #
# SDK client + scripted backends
# --------------------------------------------------------------------------- #


class RecordingClient:
    """Minimal ACP Client that records every agent → client callback."""

    def __init__(
        self,
        *,
        permission: str = "approve",
        fail_user_update: bool = False,
        fail_elicit: bool = False,
        fail_permission: bool = False,
    ) -> None:
        self.updates: list[dict[str, Any]] = []
        self.permission_requests: list[dict[str, Any]] = []
        self.elicitations: list[dict[str, Any]] = []
        self.permission = permission
        self.fail_user_update = fail_user_update
        self.fail_elicit = fail_elicit
        self.fail_permission = fail_permission
        self._failed_user_update = False

    async def session_update(self, session_id: str, update: Any, **_: Any) -> None:
        kind = getattr(update, "session_update", None) or type(update).__name__
        if self.fail_user_update and kind == "user_message_chunk" and not self._failed_user_update:
            self._failed_user_update = True
            raise RuntimeError("client update unavailable")
        content = getattr(update, "content", None)
        resource = getattr(content, "resource", None)
        self.updates.append(
            {
                "session_id": session_id,
                "kind": getattr(update, "session_update", None) or type(update).__name__,
                "text": getattr(content, "text", None),
                "resource_text": getattr(resource, "text", None),
                "resource_uri": getattr(resource, "uri", None),
                "tool_call_id": getattr(update, "tool_call_id", None),
                "title": getattr(update, "title", None),
                "status": getattr(update, "status", None),
                "tool_kind": getattr(update, "kind", None),
                "locations": [
                    getattr(location, "path", None)
                    for location in getattr(update, "locations", None) or []
                ],
                "raw_input": getattr(update, "raw_input", None),
                "raw_output": getattr(update, "raw_output", None),
                "meta": getattr(update, "field_meta", None),
                "entries": [
                    {
                        "content": getattr(entry, "content", None),
                        "status": getattr(entry, "status", None),
                    }
                    for entry in getattr(update, "entries", None) or []
                ],
                "current_mode_id": getattr(update, "current_mode_id", None),
                "config_options": [
                    getattr(option, "id", None)
                    for option in getattr(update, "config_options", None) or []
                ],
            }
        )

    async def request_permission(
        self, session_id: str, tool_call: Any, options: Any, **_: Any
    ) -> Any:
        self.permission_requests.append(
            {
                "session_id": session_id,
                "title": getattr(tool_call, "title", None),
                "options": [getattr(option, "option_id", None) for option in options],
            }
        )
        if self.fail_permission:
            raise RuntimeError("permission channel unavailable")
        if self.permission == "reject":
            return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))
        option_id = getattr(options[0], "option_id", "approve") if options else "approve"
        return RequestPermissionResponse(
            outcome=AllowedOutcome(option_id=option_id, outcome="selected")
        )

    async def create_elicitation(self, message: str, mode: Any, **_: Any) -> Any:
        self.elicitations.append({"message": message, "mode": type(mode).__name__})
        if self.fail_elicit:
            raise RuntimeError("elicitation channel unavailable")
        return AcceptElicitationResponse(action="accept", content={"answer": "yes"})

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return {"client": "ok", "method": method}

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        return None

    async def write_text_file(self, *_: Any, **__: Any) -> None:
        return None

    async def read_text_file(self, *_: Any, **__: Any) -> None:
        return None

    @property
    def kinds(self) -> list[str]:
        return [update["kind"] for update in self.updates]

    def texts(self, kind: str) -> list[str]:
        return [update["text"] or "" for update in self.updates if update["kind"] == kind]


def _elicitation_caps() -> ClientCapabilities:
    return ClientCapabilities(
        elicitation=ElicitationCapabilities(form=ElicitationFormCapabilities())
    )


@asynccontextmanager
async def open_client(
    env: Env,
    *,
    unstable: bool = True,
    headers: dict[str, str] | None = None,
    initialize: bool = True,
    protocol_version: int = 1,
    client_capabilities: ClientCapabilities | None = None,
    permission: str = "approve",
    fail_user_update: bool = False,
    fail_elicit: bool = False,
    fail_permission: bool = False,
) -> AsyncIterator[tuple[Any, RecordingClient]]:
    transport = await create_websocket_stream(env.ws_url, headers=headers)
    client = RecordingClient(
        permission=permission,
        fail_user_update=fail_user_update,
        fail_elicit=fail_elicit,
        fail_permission=fail_permission,
    )
    conn = connect_to_agent(client, transport, use_unstable_protocol=unstable)
    try:
        if initialize:
            await conn.initialize(
                protocol_version=protocol_version,
                client_capabilities=client_capabilities or ClientCapabilities(),
                client_info=Implementation(name="acp-sdk-coverage", version="1.0.0"),
            )
        yield conn, client
    finally:
        with suppress(Exception):
            await conn.close()
        with suppress(Exception):
            await transport.close()


class ScriptedBackend(FakeRuntimeBackend):
    """Replays one event script per ``stream_run`` call and records requests."""

    def __init__(self, *responses: list[Any]) -> None:
        super().__init__(models=["default"])
        self.responses = [list(response) for response in responses]
        self.requests: list[Any] = []
        self.deleted: list[str] = []

    async def stream_run(self, request: Any) -> AsyncIterator[Any]:
        index = len(self.requests)
        self.requests.append(request)
        events = self.responses[min(index, len(self.responses) - 1)]
        for event in events:
            yield event

    async def delete_run(self, run_id: str) -> None:
        self.deleted.append(run_id)


class GatedBackend(FakeRuntimeBackend):
    """Backend that blocks a turn until the test releases it."""

    def __init__(self, *, delete_error: bool = False) -> None:
        super().__init__(models=["default"])
        self.started = threading.Event()
        self.release = threading.Event()
        self.requests: list[Any] = []
        self.deleted: list[str] = []
        self.delete_error = delete_error

    async def stream_run(self, request: Any) -> AsyncIterator[Any]:
        self.requests.append(request)
        self.started.set()
        await asyncio.to_thread(self.release.wait, 5)
        yield RunCompleted(
            output_text="done",
            usage=UsageInfo(input_tokens=1, output_tokens=1, total_tokens=2),
        )

    async def delete_run(self, run_id: str) -> None:
        self.deleted.append(run_id)
        if self.delete_error:
            raise RuntimeError("delete failed")


class _EmptyStore(InMemorySessionStore):
    @property
    def available(self) -> bool:
        return False

    async def ensure_open(self) -> bool:
        return False


class _BrokenEmptyStore(InMemorySessionStore):
    async def ensure_open(self) -> bool:
        raise RuntimeError("store open failed")


class _MissingRecordStore(InMemorySessionStore):
    def __init__(self) -> None:
        super().__init__()
        self.get_record = None  # type: ignore[method-assign]

    async def upsert_record(self, record: Any) -> None:
        return None


_QUESTIONS = (
    {
        "question": "Which option should I use?",
        "header": "Choice",
        "options": [{"label": "A", "description": "first"}],
    },
)


async def _started(backend: GatedBackend) -> None:
    assert await asyncio.to_thread(backend.started.wait, 5), "backend never started"


# --------------------------------------------------------------------------- #
# initialize / capabilities
# --------------------------------------------------------------------------- #


class TestAcpSdkInitialize:
    async def test_initialize_returns_protocol_version_and_agent_info(self, sdk_env):
        env = sdk_env()
        async with open_client(env) as (conn, _):
            response = await conn.initialize(
                protocol_version=PROTOCOL_VERSION,
                client_capabilities=ClientCapabilities(),
                client_info=Implementation(name="coverage-client", version="2.0"),
            )
        assert response.protocol_version == PROTOCOL_VERSION
        assert response.agent_info.name == "flowjet-server"
        assert response.agent_info.version
        assert response.agent_capabilities.load_session is True
        assert response.agent_capabilities.prompt_capabilities.embedded_context is True
        assert response.agent_capabilities.prompt_capabilities.image is True
        assert response.agent_capabilities.prompt_capabilities.audio is False
        assert response.agent_capabilities.mcp_capabilities.http is False

    async def test_initialize_clamps_higher_protocol_version(self, sdk_env):
        env = sdk_env()
        async with open_client(env, initialize=False) as (conn, _):
            response = await conn.initialize(protocol_version=999)
        assert response.protocol_version == PROTOCOL_VERSION

    async def test_unstable_capabilities_follow_server_toggle(self, sdk_env):
        env = sdk_env(unstable=False)
        async with open_client(env, unstable=False) as (conn, _):
            caps = (
                await conn.initialize(protocol_version=1)
            ).agent_capabilities.session_capabilities
        assert caps.list is not None
        assert caps.additional_directories is not None
        assert caps.fork is None
        assert caps.resume is None
        assert caps.close is None
        with pytest.raises(RequestError) as exc:
            async with open_client(env, unstable=False) as (conn, _):
                await conn.initialize(protocol_version=1)
                await conn.fork_session(session_id="acp-missing", cwd="/tmp")
        assert exc.value.code == -32601

    async def test_degraded_store_removes_replay_capabilities(self, sdk_env):
        env = sdk_env(store=_EmptyStore())
        async with open_client(env) as (conn, _):
            caps = (await conn.initialize(protocol_version=1)).agent_capabilities
            assert caps.load_session is False
            assert caps.session_capabilities is None or caps.session_capabilities.list is None
            with pytest.raises(RequestError) as exc:
                await conn.list_sessions()
        assert exc.value.code == -32603

    async def test_no_store_still_runs_prompts(self, sdk_env):
        env = sdk_env(no_store=True)
        async with open_client(env) as (conn, _):
            caps = (await conn.initialize(protocol_version=1)).agent_capabilities
            assert caps.load_session is False
            session = await conn.new_session(cwd="/work")
            response = await conn.prompt(session_id=session.session_id, prompt=[text_block("hi")])
        assert response.stop_reason == "end_turn"

    async def test_store_open_failure_degrades_to_no_replay(self, sdk_env):
        env = sdk_env(store=_BrokenEmptyStore())
        async with open_client(env) as (conn, _):
            caps = (await conn.initialize(protocol_version=1)).agent_capabilities
            assert caps.load_session is False
            with pytest.raises(RequestError) as exc:
                await conn.load_session(cwd="/tmp", session_id="acp-missing")
        assert exc.value.code == -32603


# --------------------------------------------------------------------------- #
# session lifecycle
# --------------------------------------------------------------------------- #


class TestAcpSdkSessionLifecycle:
    async def test_new_session_persists_metadata_and_emits_commands(self, sdk_env):
        env = sdk_env()
        async with open_client(env) as (conn, client):
            session = await conn.new_session(cwd="/work", additional_directories=["/extra"])
        assert session.session_id.startswith("acp-")
        assert session.modes.current_mode_id == "agent"
        assert session.config_options[0].id == "clarification_format"
        assert "available_commands_update" in client.kinds
        record = await env.store.get_record(session.session_id)
        assert record is not None and record.cwd == "/work"
        assert record.additional_directories == ("/extra",)

    async def test_new_session_rejects_mcp_servers(self, sdk_env):
        env = sdk_env()
        async with open_client(env) as (conn, _):
            with pytest.raises(RequestError) as exc:
                await conn.new_session(
                    cwd="/tmp",
                    mcp_servers=[AcpMcpServer(name="github", server_id="gh", type="acp")],
                )
        assert exc.value.code == -32602
        assert exc.value.data["unsupported"] == ["github"]

    async def test_blank_cwd_is_not_fabricated(self, sdk_env):
        env = sdk_env()
        async with open_client(env) as (conn, _):
            session = await conn.new_session(cwd="   ")
            response = await conn.prompt(
                session_id=session.session_id, prompt=[text_block("blank workspace")]
            )
        record = await env.store.get_record(session.session_id)
        assert record is not None and record.cwd == ""
        assert response.stop_reason == "end_turn"

    async def test_list_sessions_paginates_and_filters_cwd(self, sdk_env):
        env = sdk_env(page_size=1)
        async with open_client(env) as (conn, _):
            first = await conn.new_session(cwd="/work")
            second = await conn.new_session(cwd="/other")
            filtered = await conn.list_sessions(cwd="/work")
            assert [s.session_id for s in filtered.sessions] == [first.session_id]
            page_one = await conn.list_sessions()
            page_two = await conn.list_sessions(cursor=page_one.next_cursor)
        assert page_one.next_cursor is not None
        assert {page_one.sessions[0].session_id, page_two.sessions[0].session_id} == {
            first.session_id,
            second.session_id,
        }

    async def test_load_session_replays_history(self, sdk_env):
        store = InMemorySessionStore(
            histories={
                "acp-history": [
                    HistoryEntry(kind="user", text="old question"),
                    HistoryEntry(kind="agent", text="old answer"),
                    HistoryEntry(kind="thought", text="old thought"),
                    HistoryEntry(kind="tool_call", title="read_file", tool_call_id="tc1"),
                    HistoryEntry(kind="tool_result", tool_call_id="tc1", status="completed"),
                    HistoryEntry(kind="plan", text="ignored"),
                ]
            }
        )
        await store.upsert_record(SessionRecord(session_id="acp-history", cwd="/tmp", title="Old"))
        env = sdk_env(store=store)
        async with open_client(env) as (conn, client):
            loaded = await conn.load_session(cwd="/tmp", session_id="acp-history")
            # Second load takes the "state already in registry" branch and
            # must preserve the persisted title (no new title derivation).
            await conn.load_session(cwd="/elsewhere", session_id="acp-history")
            replay_kinds = list(client.kinds)
            replay_texts = list(client.texts("agent_message_chunk"))
            client.updates.clear()
            await conn.prompt(session_id="acp-history", prompt=[text_block("continue")])
        assert loaded.modes.current_mode_id == "agent"
        assert "session_info_update" not in client.kinds
        assert (await store.get_record("acp-history")).title == "Old"
        assert "user_message_chunk" in replay_kinds
        assert "agent_message_chunk" in client.kinds
        assert "agent_thought_chunk" in client.kinds
        assert "tool_call" in replay_kinds
        assert "tool_call_update" in replay_kinds
        assert "old answer" in replay_texts

    async def test_unknown_sessions_are_rejected_across_methods(self, sdk_env):
        env = sdk_env()
        async with open_client(env) as (conn, _):
            with pytest.raises(RequestError) as load:
                await conn.load_session(cwd="/tmp", session_id="acp-missing")
            with pytest.raises(RequestError) as fork:
                await conn.fork_session(session_id="acp-missing", cwd="/tmp")
            with pytest.raises(RequestError) as resume:
                await conn.resume_session(session_id="acp-missing", cwd="/tmp")
            with pytest.raises(RequestError) as close:
                await conn.close_session(session_id="acp-missing")
        assert [exc.value.code for exc in (load, fork, resume, close)] == [-32002] * 4

    async def test_fork_resume_and_close_are_reachable(self, sdk_env):
        env = sdk_env()
        async with open_client(env) as (conn, _):
            original = await conn.new_session(cwd="/work")
            forked = await conn.fork_session(session_id=original.session_id, cwd="/fork")
            assert forked.session_id != original.session_id
            assert (await env.store.get_record(forked.session_id)).cwd == "/fork"
            resumed = await conn.resume_session(session_id=original.session_id, cwd="/resumed")
            assert resumed.modes.current_mode_id == "agent"
            await conn.close_session(session_id=forked.session_id)
            with pytest.raises(RequestError) as exc:
                await conn.prompt(session_id=forked.session_id, prompt=[text_block("hi")])
        assert exc.value.code == -32002

    async def test_session_state_is_per_connection_until_loaded(self, sdk_env):
        env = sdk_env()
        async with open_client(env) as (conn_one, _):
            created = await conn_one.new_session(cwd="/work")
        async with open_client(env) as (conn_two, _):
            with pytest.raises(RequestError) as exc:
                await conn_two.prompt(session_id=created.session_id, prompt=[text_block("hi")])
            assert exc.value.code == -32002
            await conn_two.load_session(cwd="/work", session_id=created.session_id)
            response = await conn_two.prompt(
                session_id=created.session_id, prompt=[text_block("hi")]
            )
        assert response.stop_reason == "end_turn"

    async def test_resume_with_record_but_no_live_state(self, sdk_env):
        store = InMemorySessionStore()
        await store.upsert_record(SessionRecord(session_id="acp-dormant", cwd="/original"))
        env = sdk_env(store=store)
        async with open_client(env) as (conn, _):
            resumed = await conn.resume_session(session_id="acp-dormant", cwd="/resumed")
            await conn.close_session(session_id="acp-dormant")
        assert resumed.modes.current_mode_id == "agent"

    async def test_load_with_store_missing_get_record_fails_loudly(self, sdk_env):
        env = sdk_env(store=_MissingRecordStore())
        async with open_client(env) as (conn, _):
            with pytest.raises(RequestError) as exc:
                await conn.load_session(cwd="/tmp", session_id="acp-missing")
        assert exc.value.code == -32002

    async def test_fork_with_degraded_store_fails_loudly(self, sdk_env):
        env = sdk_env(store=_EmptyStore())
        async with open_client(env) as (conn, _):
            with pytest.raises(RequestError) as exc:
                await conn.fork_session(session_id="acp-missing", cwd="/tmp")
        assert exc.value.code == -32603


# --------------------------------------------------------------------------- #
# modes and config options
# --------------------------------------------------------------------------- #


class TestAcpSdkModeAndConfig:
    async def test_set_mode_and_config_option_emit_updates(self, sdk_env):
        env = sdk_env()
        async with open_client(env) as (conn, client):
            session = await conn.new_session(cwd="/work")
            sid = session.session_id
            mode = await conn.set_session_mode(session_id=sid, mode_id="ask")
            assert mode is not None
            config = await conn.set_config_option(
                config_id="clarification_format", session_id=sid, value="json"
            )
            assert config.config_options[0].current_value == "json"
        assert "current_mode_update" in client.kinds
        assert "config_option_update" in client.kinds

    async def test_invalid_mode_and_config_are_rejected(self, sdk_env):
        env = sdk_env()
        async with open_client(env) as (conn, _):
            sid = (await conn.new_session(cwd="/work")).session_id
            with pytest.raises(RequestError) as mode:
                await conn.set_session_mode(session_id=sid, mode_id="bogus")
            with pytest.raises(RequestError) as config:
                await conn.set_config_option(config_id="bogus", session_id=sid, value="json")
            with pytest.raises(RequestError) as value:
                await conn.set_config_option(
                    config_id="clarification_format", session_id=sid, value="bogus"
                )
        assert [exc.value.code for exc in (mode, config, value)] == [-32602] * 3

    async def test_mode_is_pinned_after_a_prompt(self, sdk_env):
        env = sdk_env()
        async with open_client(env) as (conn, _):
            sid = (await conn.new_session(cwd="/work")).session_id
            await conn.set_session_mode(session_id=sid, mode_id="ask")
            await conn.prompt(session_id=sid, prompt=[text_block("hello")])
            with pytest.raises(RequestError) as exc:
                await conn.set_session_mode(session_id=sid, mode_id="agent")
        assert exc.value.data == {"reason": "interaction_mode_conflict"}

    async def test_setting_the_current_mode_is_a_no_op(self, sdk_env):
        env = sdk_env()
        async with open_client(env) as (conn, client):
            sid = (await conn.new_session(cwd="/work")).session_id
            client.updates.clear()
            await conn.set_session_mode(session_id=sid, mode_id="agent")
        assert "current_mode_update" not in client.kinds


# --------------------------------------------------------------------------- #
# prompt + event projection
# --------------------------------------------------------------------------- #


class TestAcpSdkPrompt:
    async def test_prompt_streams_text_usage_and_title(self, sdk_env):
        env = sdk_env()
        async with open_client(env) as (conn, client):
            sid = (await conn.new_session(cwd="/work")).session_id
            response = await conn.prompt(session_id=sid, prompt=[text_block("Hello ACP SDK")])
        assert response.stop_reason == "end_turn"
        assert response.usage is not None and response.usage.total_tokens > 0
        assert "Echo: Hello ACP SDK" in "".join(client.texts("agent_message_chunk"))
        assert "user_message_chunk" in client.kinds
        assert "agent_thought_chunk" in client.kinds
        assert "session_info_update" in client.kinds

    async def test_prompt_flattens_resources_and_attaches_images(self, sdk_env):
        backend = ScriptedBackend([RunCompleted(output_text="ok")])
        env = sdk_env(backend=backend)
        async with open_client(env) as (conn, _):
            sid = (await conn.new_session(cwd="/work")).session_id
            await conn.prompt(
                session_id=sid,
                prompt=[
                    text_block("Please read "),
                    ResourceContentBlock(type="resource_link", name="notes", uri="file:///notes"),
                    resource_block(embedded_text_resource(uri="file:///ctx", text="CONTEXT")),
                    ImageContentBlock(type="image", data="aGVsbG8=", mime_type="image/png"),
                ],
            )
        request = backend.requests[-1]
        assert "file:///notes" in request.input_text
        assert "CONTEXT" in request.input_text
        assert request.attachments == ({"mime_type": "image/png", "data": "aGVsbG8="},)
        assert request.metadata["workspace"] == "/work"
        assert request.metadata["source"] == "acp"

    async def test_audio_blocks_are_rejected(self, sdk_env):
        env = sdk_env()
        async with open_client(env) as (conn, _):
            sid = (await conn.new_session(cwd="/work")).session_id
            with pytest.raises(RequestError) as exc:
                await conn.prompt(
                    session_id=sid,
                    prompt=[AudioContentBlock(type="audio", data="AAAA", mime_type="audio/wav")],
                )
        assert exc.value.code == -32602
        assert exc.value.data["reason"] == "audio_not_supported"

    async def test_unknown_session_prompt_is_not_found(self, sdk_env):
        env = sdk_env()
        async with open_client(env) as (conn, _):
            with pytest.raises(RequestError) as exc:
                await conn.prompt(session_id="acp-missing", prompt=[text_block("hi")])
        assert exc.value.code == -32002

    async def test_concurrent_prompts_are_rejected(self, sdk_env):
        backend = GatedBackend()
        env = sdk_env(backend=backend)
        async with open_client(env) as (conn, _):
            sid = (await conn.new_session(cwd="/work")).session_id
            first = asyncio.create_task(conn.prompt(session_id=sid, prompt=[text_block("first")]))
            await _started(backend)
            with pytest.raises(RequestError) as exc:
                await conn.prompt(session_id=sid, prompt=[text_block("second")])
            backend.release.set()
            assert (await first).stop_reason == "end_turn"
        assert exc.value.data == {"reason": "turn_in_flight"}

    async def test_cancel_stops_turn_and_deletes_run(self, sdk_env):
        backend = GatedBackend()
        env = sdk_env(backend=backend)
        async with open_client(env) as (conn, _):
            sid = (await conn.new_session(cwd="/work")).session_id
            turn = asyncio.create_task(conn.prompt(session_id=sid, prompt=[text_block("slow")]))
            await _started(backend)
            await conn.cancel(session_id=sid)
            await asyncio.sleep(0.05)
            backend.release.set()
            response = await turn
        assert response.stop_reason == "cancelled"
        assert backend.deleted and backend.deleted[0].startswith("acp-")

    async def test_close_cancels_an_active_turn(self, sdk_env):
        backend = GatedBackend()
        env = sdk_env(backend=backend)
        async with open_client(env) as (conn, _):
            sid = (await conn.new_session(cwd="/work")).session_id
            turn = asyncio.create_task(conn.prompt(session_id=sid, prompt=[text_block("slow")]))
            await _started(backend)
            await conn.close_session(session_id=sid)
            backend.release.set()
            response = await turn
        assert response.stop_reason == "cancelled"
        assert backend.deleted

    async def test_tool_progress_plan_and_narration_are_projected(self, sdk_env):
        events = [
            RunStarted(run_id="r1", model="default"),
            Narration(text="Let me check that."),
            Progress(
                stage="Step",
                message="Step 1/2",
                raw={
                    "type": "soothe.step.progress",
                    "step": 1,
                    "steps": 2,
                    "done": 0,
                    "status": "in_progress",
                    "todo": "Check the file",
                },
            ),
            Progress(
                stage="Tool",
                message="Reading",
                raw={
                    "type": "soothe.tool.started",
                    "tool": "read_file",
                    "tool_call_id": "c1",
                    "args": {"path": "/tmp/a.txt"},
                },
            ),
            ToolStarted(tool="read_file", call_id="c2", args={"file_path": "/tmp/b.txt"}),
            ToolCompleted(tool="read_file", ok=True, call_id="c2", detail="read"),
            OutputTextDelta(delta="done"),
            RunCompleted(
                output_text="done", usage=UsageInfo(input_tokens=2, output_tokens=1, total_tokens=3)
            ),
        ]
        backend = ScriptedBackend(events)
        env = sdk_env(backend=backend)
        async with open_client(env) as (conn, client):
            sid = (await conn.new_session(cwd="/work")).session_id
            response = await conn.prompt(
                session_id=sid, prompt=[text_block("do work")], emit_tools=True
            )
        assert response.stop_reason == "end_turn"
        assert "Let me check that." in "".join(client.texts("agent_thought_chunk"))
        assert "plan" in client.kinds
        assert "tool_call" in client.kinds
        assert any(update["tool_kind"] == "read" for update in client.updates)
        assert any(update["raw_input"] == {"file_path": "/tmp/b.txt"} for update in client.updates)
        assert any(update["status"] == "completed" for update in client.updates)
        assert any(
            update["meta"] and update["meta"].get("type") == "soothe.tool.started"
            for update in client.updates
        )
        assert backend.requests[-1].metadata["emit_tools"] is True

    async def test_run_failure_is_projected_to_agent_message(self, sdk_env):
        backend = ScriptedBackend([RunFailed(message="boom", code="boom", exc_type="ValueError")])
        env = sdk_env(backend=backend)
        async with open_client(env) as (conn, client):
            sid = (await conn.new_session(cwd="/work")).session_id
            response = await conn.prompt(session_id=sid, prompt=[text_block("fail")])
        assert response.stop_reason == "end_turn"
        assert any(
            "Error: ValueError: boom" in text for text in client.texts("agent_message_chunk")
        )

    async def test_cancelled_run_failure_maps_to_cancelled_stop_reason(self, sdk_env):
        backend = ScriptedBackend([RunFailed(message="stopped", code="cancelled")])
        env = sdk_env(backend=backend)
        async with open_client(env) as (conn, _):
            sid = (await conn.new_session(cwd="/work")).session_id
            response = await conn.prompt(session_id=sid, prompt=[text_block("stop")])
        assert response.stop_reason == "cancelled"

    async def test_resource_uri_tool_kinds_and_failure_traceback(self, sdk_env):
        refresh = {
            "type": "soothe.tool.started",
            "tool": "read_file",
            "tool_call_id": "c1",
            "args": {"path": "/tmp/a.txt"},
        }
        events = [
            Progress(
                stage="Step", message="invalid", raw={"type": "soothe.step.progress", "steps": "3"}
            ),
            Progress(
                stage="Step",
                message="Step 2/3",
                raw={
                    "type": "soothe.step.progress",
                    "step": 2,
                    "steps": 3,
                    "done": 1,
                    "status": "completed",
                    "todo": "Second step",
                },
            ),
            ToolStarted(tool="read_file", call_id="c1"),
            Progress(stage="Tool", message="refresh one", raw=refresh),
            Progress(stage="Tool", message="refresh two", raw=refresh),
            ToolStarted(tool="run_command", call_id="c2"),
            ToolCompleted(tool="run_command", ok=True, call_id="c2", preview="ran command"),
            ToolStarted(tool="web_search", call_id="c3"),
            ToolCompleted(tool="web_search", ok=True, call_id="c3", detail="searched"),
            ToolStarted(tool="mystery_tool", call_id="c4"),
            ToolCompleted(tool="mystery_tool", ok=True, call_id="c4"),
            RunFailed(
                message="kaboom",
                code="boom",
                exc_type="RuntimeError",
                traceback="Traceback (most recent call last): ...",
            ),
        ]
        backend = ScriptedBackend(events)
        env = sdk_env(backend=backend)
        async with open_client(env) as (conn, client):
            sid = (await conn.new_session(cwd="/work")).session_id
            response = await conn.prompt(
                session_id=sid,
                prompt=[
                    text_block("inspect "),
                    resource_block(
                        BlobResourceContents(
                            uri="file:///blob.bin",
                            blob="AA==",
                            mime_type="application/octet-stream",
                        )
                    ),
                ],
            )
        assert response.stop_reason == "end_turn"
        assert "file:///blob.bin" in backend.requests[-1].input_text
        kinds = {update["tool_kind"] for update in client.updates}
        assert {"execute", "fetch", "other", "read"} <= kinds
        assert any(update["raw_output"] == {"preview": "ran command"} for update in client.updates)
        plan = next(update for update in client.updates if update["kind"] == "plan")
        assert [entry["status"] for entry in plan["entries"]] == [
            "completed",
            "completed",
            "pending",
        ]
        refresh_thoughts = [
            update
            for update in client.updates
            if update["kind"] == "agent_thought_chunk"
            and (update["meta"] or {}).get("type") == "soothe.tool.started"
        ]
        assert len(refresh_thoughts) == 1
        assert any(
            "Error: RuntimeError: kaboom" in text for text in client.texts("agent_message_chunk")
        )

    async def test_empty_payloads_and_interrupt_without_ids(self, sdk_env):
        raw = {"type": "soothe.tool.started", "args": {"path": "/tmp/a.txt"}}
        backend = ScriptedBackend(
            [
                Narration(text=""),
                Progress(stage="Tool", message="no ids", raw=raw),
                InterruptWaiting(message="no interrupt ids"),
                RunFailed(message="still running", code="boom"),
                UsageInfo(input_tokens=1, output_tokens=1, total_tokens=2),
                OutputTextDelta(delta="recovered"),
                RunCompleted(output_text="recovered"),
            ]
        )
        env = sdk_env(backend=backend)
        async with open_client(env) as (conn, client):
            sid = (await conn.new_session(cwd="/work")).session_id
            response = await conn.prompt(session_id=sid, prompt=[text_block("edge")])
        assert response.stop_reason == "end_turn"
        assert "recovered" in "".join(client.texts("agent_message_chunk"))
        refresh_thoughts = [
            update
            for update in client.updates
            if update["kind"] == "agent_thought_chunk"
            and (update["meta"] or {}).get("type") == "soothe.tool.started"
        ]
        assert len(refresh_thoughts) == 1


# --------------------------------------------------------------------------- #
# clarification + approval escalation
# --------------------------------------------------------------------------- #


class TestAcpSdkClarificationAndApproval:
    @pytest.mark.parametrize("fmt", ["markdown", "json", "both"])
    async def test_clarification_formats_reach_the_client(self, sdk_env, fmt):
        backend = ScriptedBackend(
            [InterruptWaiting(message="Need input", questions=_QUESTIONS, interrupt_ids=("i1",))]
        )
        env = sdk_env(backend=backend, clarification_format=fmt)
        async with open_client(env, client_capabilities=_elicitation_caps()) as (conn, client):
            sid = (await conn.new_session(cwd="/work")).session_id
            response = await conn.prompt(session_id=sid, prompt=[text_block("ask")])
        texts = "".join(client.texts("agent_message_chunk"))
        payloads = [update["resource_text"] or "" for update in client.updates]
        assert response.stop_reason == "end_turn"
        assert client.elicitations, "elicitation capability should trigger client callback"
        if fmt in ("markdown", "both"):
            assert "Which option should I use?" in texts
        if fmt in ("json", "both"):
            assert any("Which option should I use?" in payload for payload in payloads)
            structured = next(json.loads(payload) for payload in payloads if payload)
            assert structured["interrupt_ids"] == ["i1"]
        if fmt == "json":
            assert not texts

    async def test_session_config_overrides_clarification_format(self, sdk_env):
        backend = ScriptedBackend(
            [InterruptWaiting(message="Need input", questions=_QUESTIONS, interrupt_ids=("i1",))]
        )
        env = sdk_env(backend=backend, clarification_format="markdown")
        async with open_client(env) as (conn, client):
            sid = (await conn.new_session(cwd="/work")).session_id
            await conn.set_config_option(
                config_id="clarification_format", session_id=sid, value="json"
            )
            await conn.prompt(session_id=sid, prompt=[text_block("ask")])
        assert all(not text for text in client.texts("agent_message_chunk"))
        assert any(
            update["resource_text"] and "Which option should I use?" in update["resource_text"]
            for update in client.updates
        )

    async def test_approval_approve_resumes_the_run(self, sdk_env):
        backend = ScriptedBackend(
            [
                InterruptWaiting(
                    message="Approve?",
                    action_requests=(
                        {"tool": "write_file", "args": {"file_path": "a.py"}, "id": "int-1"},
                    ),
                    interrupt_ids=("int-1",),
                )
            ],
            [RunCompleted(output_text="approved")],
        )
        env = sdk_env(backend=backend)
        async with open_client(env) as (conn, client):
            sid = (await conn.new_session(cwd="/work")).session_id
            response = await conn.prompt(session_id=sid, prompt=[text_block("write")])
        assert response.stop_reason == "end_turn"
        assert client.permission_requests
        assert set(client.permission_requests[0]["options"]) >= {"approve", "reject"}
        assert len(backend.requests) == 2
        assert backend.requests[1].resume_value == {"decisions": [{"type": "approve"}]}
        assert "approved" in "".join(client.texts("agent_message_chunk"))

    async def test_approval_reject_returns_refusal(self, sdk_env):
        backend = ScriptedBackend(
            [
                InterruptWaiting(
                    message="Approve?",
                    action_requests=({"tool": "write_file", "id": "int-1"},),
                    interrupt_ids=("int-1",),
                )
            ],
            [RunCompleted(output_text="")],
        )
        env = sdk_env(backend=backend)
        async with open_client(env, permission="reject") as (conn, client):
            sid = (await conn.new_session(cwd="/work")).session_id
            response = await conn.prompt(session_id=sid, prompt=[text_block("write")])
        assert response.stop_reason == "refusal"
        assert backend.requests[1].resume_value == {"decisions": [{"type": "reject"}]}
        assert any(update["status"] == "failed" for update in client.updates)

    async def test_elicitation_failure_and_zero_timeout_keep_baseline(self, sdk_env):
        backend = ScriptedBackend(
            [InterruptWaiting(message="Need input", questions=_QUESTIONS, interrupt_ids=("i1",))]
        )
        env = sdk_env(backend=backend, approval_timeout=0)
        async with open_client(env, client_capabilities=_elicitation_caps(), fail_elicit=True) as (
            conn,
            client,
        ):
            sid = (await conn.new_session(cwd="/work")).session_id
            response = await conn.prompt(session_id=sid, prompt=[text_block("ask")])
        assert response.stop_reason == "end_turn"
        assert "Which option should I use?" in "".join(client.texts("agent_message_chunk"))
        assert client.elicitations

    async def test_permission_failure_without_timeout_denies_by_default(self, sdk_env):
        backend = ScriptedBackend(
            [
                InterruptWaiting(
                    message="Approve?",
                    action_requests=(
                        {"tool": "bash", "id": "int-1"},
                        {"tool": "bash", "id": "int-2"},
                    ),
                    interrupt_ids=("int-1", "int-2"),
                )
            ],
            [RunCompleted(output_text="")],
        )
        env = sdk_env(backend=backend, approval_timeout=0)
        async with open_client(env, fail_permission=True) as (conn, _):
            sid = (await conn.new_session(cwd="/work")).session_id
            response = await conn.prompt(session_id=sid, prompt=[text_block("write")])
        assert response.stop_reason == "refusal"
        assert backend.requests[1].resume_value == {
            "int-1": {"decisions": [{"type": "reject"}]},
            "int-2": {"decisions": [{"type": "reject"}]},
        }


# --------------------------------------------------------------------------- #
# extensions + auth
# --------------------------------------------------------------------------- #


class TestAcpSdkExtensionsAndAuth:
    async def test_ext_methods_reach_the_agent_extension_namespace(self, sdk_env):
        env = sdk_env()
        async with open_client(env) as (conn, _):
            ping = await conn.ext_method("flowjet/ping", {})
            assert ping["version"]
            with pytest.raises(RequestError) as exc:
                await conn.ext_method("unknown/method", {})
        assert exc.value.code == -32601

    async def test_ext_notification_is_a_noop_but_keeps_connection_alive(self, sdk_env):
        env = sdk_env()
        async with open_client(env) as (conn, _):
            await conn.ext_notification("flowjet/log", {"message": "hello"})
            sessions = await conn.list_sessions()
        assert sessions.sessions == []

    async def test_authenticate_is_rejected(self, sdk_env):
        env = sdk_env()
        async with open_client(env) as (conn, _):
            with pytest.raises(RequestError) as exc:
                await conn.authenticate(method_id="password")
        assert exc.value.code == -32000

    async def test_bearer_auth_rejects_anonymous_and_accepts_header(self, sdk_env):
        env = sdk_env(api_key="sdk-secret")
        with pytest.raises(Exception):
            async with open_client(env):
                pass
        async with open_client(env, headers={"Authorization": "Bearer sdk-secret"}) as (conn, _):
            response = await conn.initialize(protocol_version=1)
        assert response.agent_info.name == "flowjet-server"

    async def test_cancel_ignores_unknown_session(self, sdk_env):
        env = sdk_env()
        async with open_client(env) as (conn, _):
            await conn.cancel(session_id="acp-missing")
            idle = await conn.new_session(cwd="/work")
            await conn.cancel(session_id=idle.session_id)
            # A follow-up request proves the notification did not break the connection.
            assert [s.session_id for s in (await conn.list_sessions()).sessions] == [
                idle.session_id
            ]

    async def test_cancel_survives_backend_delete_failure(self, sdk_env):
        backend = GatedBackend(delete_error=True)
        env = sdk_env(backend=backend)
        async with open_client(env) as (conn, _):
            sid = (await conn.new_session(cwd="/work")).session_id
            turn = asyncio.create_task(conn.prompt(session_id=sid, prompt=[text_block("slow")]))
            await _started(backend)
            await conn.cancel(session_id=sid)
            await asyncio.sleep(0.05)
            backend.release.set()
            response = await turn
        assert response.stop_reason == "cancelled"
        assert backend.deleted

    async def test_close_survives_backend_delete_failure(self, sdk_env):
        backend = GatedBackend(delete_error=True)
        env = sdk_env(backend=backend)
        async with open_client(env) as (conn, _):
            sid = (await conn.new_session(cwd="/work")).session_id
            turn = asyncio.create_task(conn.prompt(session_id=sid, prompt=[text_block("slow")]))
            await _started(backend)
            await conn.close_session(session_id=sid)
            backend.release.set()
            response = await turn
        assert response.stop_reason == "cancelled"
        assert backend.deleted


# --------------------------------------------------------------------------- #
# Internal seams (not exposed through the ACP wire protocol)
# --------------------------------------------------------------------------- #


class TestAcpSdkInternalSeams:
    async def test_connection_registry_creates_stable_router_connection(self):
        registry = FlowJetRegistry(use_unstable_protocol=False)
        state = registry.create(lambda _client: FlowJetAcpAgent(backend=FakeRuntimeBackend()))
        assert isinstance(state, FlowJetConnectionState)
        assert state.connection_id in registry._connections
        assert state._agent_conn._conn._handler._use_unstable_protocol is False
        await registry.close_all()
        assert registry._connections == {}

    async def test_session_registry_helpers(self):
        registry = SessionRegistry()
        assert registry.ids() == ()
        assert registry.has_established() is False
        await registry.release("acp-missing")
        registry.create("acp-one", cwd="/work")
        assert registry.ids() == ("acp-one",)
        assert registry.has_established() is True

    def test_mcp_guard_dict_server_names(self):
        agent = FlowJetAcpAgent(backend=FakeRuntimeBackend(), client=RecordingClient())
        with pytest.raises(RequestError) as exc:
            agent._mcp_guard([{"name": "dict-server"}, {"id": "id-server"}, {}])
        assert exc.value.data["unsupported"] == ["dict-server", "id-server", "unnamed"]

    async def test_user_update_failure_falls_back_to_text_block(self):
        client = RecordingClient(fail_user_update=True)
        agent = FlowJetAcpAgent(
            backend=FakeRuntimeBackend(), client=client, registry=SessionRegistry()
        )
        state = agent._registry.create("acp-direct", cwd="/work")
        await agent._emit_user_blocks(state, [text_block("resilient input")])
        assert "resilient input" in "".join(client.texts("user_message_chunk"))

    def test_prompt_blocks_without_uri_or_text_are_ignored(self):
        prompt = [
            SimpleNamespace(type="resource", resource=SimpleNamespace(text=None, uri="")),
            SimpleNamespace(type="resource_link", uri=None),
        ]
        assert _extract_prompt_text(prompt) == ""

    async def test_store_without_ensure_open_uses_availability_flag(self):
        available = FlowJetAcpAgent(
            backend=FakeRuntimeBackend(),
            client=RecordingClient(),
            store=SimpleNamespace(available=True),
        )
        unavailable = FlowJetAcpAgent(
            backend=FakeRuntimeBackend(),
            client=RecordingClient(),
            store=SimpleNamespace(available=False),
        )
        assert await available._store_ready() is True
        assert await unavailable._store_ready() is False

    async def test_emit_without_client_is_a_no_op(self):
        agent = FlowJetAcpAgent(backend=FakeRuntimeBackend(), client=None)
        state = agent._registry.create("acp-direct", cwd="/work")
        await agent._emit(state, text_block("ignored"))

    async def test_user_block_without_text_has_no_fallback(self):
        client = RecordingClient(fail_user_update=True)
        agent = FlowJetAcpAgent(
            backend=FakeRuntimeBackend(), client=client, registry=SessionRegistry()
        )
        state = agent._registry.create("acp-direct", cwd="/work")
        await agent._emit_user_blocks(
            state, [ImageContentBlock(type="image", data="AA==", mime_type="image/png")]
        )
        assert client.kinds == []

    async def test_approval_without_client_denies_by_default(self):
        agent = FlowJetAcpAgent(backend=FakeRuntimeBackend(), client=None)
        state = agent._registry.create("acp-direct", cwd="/work")
        event = InterruptWaiting(action_requests=({"tool": "bash", "id": "int-1"},))
        resume, denied = await agent._resolve_approval(state, event)
        assert denied is True
        assert resume == {"decisions": [{"type": "reject"}]}
