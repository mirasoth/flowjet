"""Unit tests for the RFC-006 ACP agent contract."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass

import pytest
from acp.exceptions import RequestError

from flowjet.core.events import ModelInfo, RunCompleted, RunRequest, RuntimeEvent
from flowjet.core.sessions import (
    InMemorySessionStore,
    SessionRecord,
    SessionStoreDegradedError,
)
from flowjet.server.acp.agent import FlowJetAcpAgent
from flowjet.server.acp.session import SessionRegistry


@dataclass
class _TextBlock:
    text: str


class _Backend:
    def __init__(self) -> None:
        self.requests: list[RunRequest] = []
        self.deleted: list[str] = []

    async def list_models(self) -> list[ModelInfo]:
        return [ModelInfo(id="default")]

    async def delete_run(self, run_id: str) -> None:
        self.deleted.append(run_id)

    async def stream_run(self, request: RunRequest) -> AsyncIterator[RuntimeEvent]:
        self.requests.append(request)
        yield RunCompleted(output_text="ok")


class _Client:
    def __init__(self) -> None:
        self.updates: list[tuple[str, object]] = []

    async def session_update(self, session_id: str, update, **kwargs) -> None:  # type: ignore[no-untyped-def]
        self.updates.append((session_id, update))

    @property
    def kinds(self) -> list[str]:
        return [str(getattr(update, "session_update", None)) for _, update in self.updates]


_DEFAULT = object()


def _agent(backend=None, client=None, store=_DEFAULT, **kwargs):  # type: ignore[no-untyped-def]
    return FlowJetAcpAgent(
        backend=backend or _Backend(),
        client=client or _Client(),
        registry=SessionRegistry(),
        store=InMemorySessionStore() if store is _DEFAULT else store,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_initialize_shapes_capabilities_from_store_and_flag():
    agent = _agent()
    resp = await agent.initialize(1, client_capabilities={"plan": {}})
    caps = resp.agent_capabilities
    assert caps.load_session is True
    assert caps.prompt_capabilities.image is True
    assert caps.prompt_capabilities.audio is False
    assert caps.session_capabilities.list is not None
    assert caps.session_capabilities.fork is not None
    assert agent._client_capabilities == {"plan": {}}

    disabled = _agent(use_unstable_protocol=False)
    caps = (await disabled.initialize(1)).agent_capabilities
    assert caps.session_capabilities.fork is None
    assert caps.session_capabilities.close is None

    degraded = _agent(store=None)
    caps = (await degraded.initialize(1)).agent_capabilities
    assert caps.load_session is False
    assert caps.session_capabilities.list is None


@pytest.mark.asyncio
async def test_new_session_persists_metadata_and_emits_commands():
    store = InMemorySessionStore()
    client = _Client()
    agent = _agent(client=client, store=store)
    resp = await agent.new_session(cwd="/work", additional_directories=["/extra"])
    record = await store.get_record(resp.session_id)
    assert record is not None and record.cwd == "/work"
    assert record.additional_directories == ("/extra",)
    assert "available_commands_update" in client.kinds
    assert resp.modes.current_mode_id == "agent"
    assert resp.config_options[0].id == "clarification_format"


@pytest.mark.asyncio
async def test_mcp_servers_and_audio_are_rejected_loudly():
    agent = _agent()
    with pytest.raises(RequestError) as exc:
        await agent.new_session(cwd="/work", mcp_servers=[{"name": "gh"}])
    assert exc.value.code == -32602
    sid = (await agent.new_session(cwd="/work")).session_id
    with pytest.raises(RequestError) as exc:
        await agent.prompt(sid, [type("Audio", (), {"type": "audio", "data": "x"})()])
    assert exc.value.code == -32602


@pytest.mark.asyncio
async def test_load_requires_store_and_known_session():
    agent = _agent(store=None)
    with pytest.raises(RequestError) as exc:
        await agent.load_session(cwd="/work", session_id="acp-missing")
    assert exc.value.code == -32603
    known = _agent()
    with pytest.raises(RequestError) as exc:
        await known.load_session(cwd="/work", session_id="acp-missing")
    assert exc.value.code == -32002


@pytest.mark.asyncio
async def test_list_sessions_uses_store_paging():
    store = InMemorySessionStore()
    for name in ("acp-a", "acp-b", "acp-c"):
        await store.upsert_record(SessionRecord(session_id=name, cwd="/work", title="T"))
    agent = _agent(store=store, session_page_size=2)
    page = await agent.list_sessions()
    assert len(page.sessions) == 2
    assert page.next_cursor is not None
    filtered = await agent.list_sessions(cwd="/other")
    assert filtered.sessions == []
    second = await agent.list_sessions(cursor=page.next_cursor)
    assert second.sessions[0].session_id == "acp-c"


@pytest.mark.asyncio
async def test_list_sessions_reports_a_lost_cursor_instead_of_reordering():
    class _DegradedStore(InMemorySessionStore):
        async def list_sessions(self, *, cwd=None, cursor=None, limit=50):  # type: ignore[no-untyped-def]
            if cursor is not None:
                raise SessionStoreDegradedError("checkpoint-ordered listing is unavailable")
            return await super().list_sessions(cwd=cwd, cursor=cursor, limit=limit)

    store = _DegradedStore()
    await store.upsert_record(SessionRecord(session_id="acp-a", cwd="/work", title="T"))
    agent = _agent(store=store)
    # The ordering behind the cursor is gone: the client is told so rather
    # than handed a page from a different ordering.
    with pytest.raises(RequestError) as exc:
        await agent.list_sessions(cursor="ckpt:0007")
    assert exc.value.code == -32603
    assert exc.value.data["hint"] == "restart listing without a cursor"


@pytest.mark.asyncio
async def test_mode_and_config_changes_are_honest():
    client = _Client()
    agent = _agent(client=client)
    created = await agent.new_session(cwd="/work")
    sid = created.session_id
    with pytest.raises(RequestError) as exc:
        await agent.set_session_mode(sid, "bogus")
    assert exc.value.code == -32602
    await agent.set_session_mode(sid, "ask")
    assert "current_mode_update" in client.kinds
    assert agent._registry.require(sid).mode == "ask"
    await agent.set_config_option("clarification_format", sid, "json")
    assert "config_option_update" in client.kinds
    with pytest.raises(RequestError) as exc:
        await agent.set_config_option("unknown", sid, "json")
    assert exc.value.code == -32602
    await agent.prompt(sid, [_TextBlock("hello")])
    with pytest.raises(RequestError) as exc:
        await agent.set_session_mode(sid, "agent")
    assert exc.value.data == {"reason": "interaction_mode_conflict"}


@pytest.mark.asyncio
async def test_authenticate_and_extensions():
    agent = _agent()
    with pytest.raises(RequestError) as exc:
        await agent.authenticate("x")
    assert exc.value.code == -32000
    assert (await agent.ext_method("flowjet/ping", {}))["version"]
    with pytest.raises(RequestError) as exc:
        await agent.ext_method("unknown", {})
    assert exc.value.code == -32601


@pytest.mark.asyncio
async def test_fork_resume_close_and_cancel_use_run_ids():
    store = InMemorySessionStore()
    backend = _Backend()
    agent = _agent(backend=backend, store=store)
    parent = await agent.new_session(cwd="/work")
    sid = parent.session_id
    forked = await agent.fork_session(session_id=sid, cwd="/fork")
    assert forked.session_id != sid
    assert (await store.get_record(forked.session_id)).cwd == "/fork"
    await agent.resume_session(session_id=sid, cwd="/work")
    await agent.prompt(sid, [_TextBlock("hi")])
    assert backend.requests[-1].run_id is not None
    assert backend.requests[-1].metadata["workspace"] == "/work"
    await agent.close_session(sid)
    with pytest.raises(RequestError) as exc:
        await agent.prompt(sid, [_TextBlock("hi")])
    assert exc.value.code == -32002
    # persist state survives close
    assert await store.get_record(sid) is not None


@pytest.mark.asyncio
async def test_concurrent_prompt_is_rejected():
    gate = asyncio.Event()

    class _Slow(_Backend):
        async def stream_run(self, request: RunRequest) -> AsyncIterator[RuntimeEvent]:
            self.requests.append(request)
            await gate.wait()
            yield RunCompleted(output_text="ok")

    agent = _agent(backend=_Slow())
    sid = (await agent.new_session(cwd="/work")).session_id
    first = asyncio.create_task(agent.prompt(sid, [_TextBlock("hi")]))
    await asyncio.sleep(0)
    with pytest.raises(RequestError) as exc:
        await agent.prompt(sid, [_TextBlock("again")])
    assert exc.value.data == {"reason": "turn_in_flight"}
    gate.set()
    await first


@pytest.mark.asyncio
async def test_cancel_calls_delete_run_with_the_run_id():
    gate = asyncio.Event()
    started = asyncio.Event()

    class _Slow(_Backend):
        async def stream_run(self, request: RunRequest) -> AsyncIterator[RuntimeEvent]:
            self.requests.append(request)
            started.set()
            await gate.wait()
            yield RunCompleted(output_text="ok")

    backend = _Slow()
    agent = _agent(backend=backend)
    sid = (await agent.new_session(cwd="/work")).session_id
    task = asyncio.create_task(agent.prompt(sid, [_TextBlock("hi")]))
    await started.wait()
    await agent.cancel(sid)
    gate.set()
    response = await task
    assert response.stop_reason == "cancelled"
    assert backend.deleted == [backend.requests[0].run_id]
