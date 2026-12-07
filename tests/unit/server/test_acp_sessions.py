"""Session storage layer: index, in-memory double, and checkpoint-backed store.

The fake saver mirrors the portable checkpointer API (``alist`` ordered by
``checkpoint_id DESC``, ``aget_tuple``, ``aput``, ``acopy_thread`` raising
``NotImplementedError`` like both installed savers).
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from flowjet.core.agent.workspace import Checkpointers
from flowjet.core.bridges.base import IsolatingBackendBuilder
from flowjet.core.runtime.isolation import CheckpointSessionStore as ExportedStore
from flowjet.core.runtime.isolation.session_store import CheckpointSessionStore
from flowjet.core.sessions import (
    HistoryEntry,
    InMemorySessionStore,
    SessionIndex,
    SessionRecord,
    SessionStoreDegradedError,
)


def _row(
    thread_id: str,
    checkpoint_id: str,
    ts: str,
    *,
    messages: list[Any] | None = None,
    workspace: str = "/work/a",
    pending_writes: list[Any] | None = None,
    channel_versions: dict[str, Any] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        config={
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": "",
                "checkpoint_id": checkpoint_id,
            }
        },
        checkpoint={
            "id": checkpoint_id,
            "ts": ts,
            "channel_values": {"messages": messages or []},
            "channel_versions": channel_versions or {},
        },
        metadata={"workspace": workspace, "step": 1},
        parent_config=None,
        pending_writes=pending_writes or [],
    )


def _cid(row: SimpleNamespace) -> str:
    return row.config["configurable"]["checkpoint_id"]


class FakeSaver:
    """In-memory stand-in for a portable langgraph checkpointer."""

    def __init__(self, rows: list[SimpleNamespace] | None = None, *, copy_raises: bool = True):
        self.rows = list(rows or [])
        self.copy_raises = copy_raises
        self.alist_calls: list[dict[str, Any]] = []
        self.aput_calls: list[dict[str, Any]] = []
        self.copy_calls: list[tuple[str, str]] = []

    def _ordered(self) -> list[SimpleNamespace]:
        return sorted(self.rows, key=_cid, reverse=True)

    async def alist(
        self,
        config: Any,
        *,
        filter: dict[str, Any] | None = None,
        before: dict[str, Any] | None = None,
        limit: int | None = None,
    ):
        self.alist_calls.append(
            {"config": config, "filter": filter, "before": before, "limit": limit}
        )
        rows = self._ordered()
        if config is not None:
            tid = config["configurable"]["thread_id"]
            rows = [r for r in rows if r.config["configurable"]["thread_id"] == tid]
        if filter:
            for key, value in filter.items():
                rows = [r for r in rows if r.metadata.get(key) == value]
        if before is not None:
            cid = before["configurable"]["checkpoint_id"]
            rows = [r for r in rows if _cid(r) < cid]
        if limit is not None:
            rows = rows[:limit]
        for row in rows:
            yield row

    async def aget_tuple(self, config: Any) -> SimpleNamespace | None:
        tid = config["configurable"]["thread_id"]
        rows = [r for r in self._ordered() if r.config["configurable"]["thread_id"] == tid]
        return rows[0] if rows else None

    async def aput(
        self,
        config: Any,
        checkpoint: dict[str, Any],
        metadata: dict[str, Any],
        new_versions: dict[str, Any],
    ) -> dict[str, Any]:
        self.aput_calls.append(
            {
                "config": config,
                "checkpoint": checkpoint,
                "metadata": metadata,
                "new_versions": new_versions,
            }
        )
        configurable = dict(config["configurable"])
        configurable["checkpoint_id"] = checkpoint["id"]
        self.rows.append(
            SimpleNamespace(
                config={"configurable": configurable},
                checkpoint=checkpoint,
                metadata=metadata,
                parent_config=None,
                pending_writes=[],
            )
        )
        return {"configurable": configurable}

    async def acopy_thread(self, source_id: str, target_id: str) -> None:
        self.copy_calls.append((source_id, target_id))
        if self.copy_raises:
            raise NotImplementedError
        for row in list(self.rows):
            if row.config["configurable"]["thread_id"] != source_id:
                continue
            config = {"configurable": {**row.config["configurable"], "thread_id": target_id}}
            await self.aput(config, row.checkpoint, row.metadata, {})


@pytest.fixture()
def tmp_path() -> Iterator[Path]:
    """Per-test temp dir, independent of pytest's shared basetemp."""
    with tempfile.TemporaryDirectory(prefix="flowjet-acp-sessions-") as directory:
        yield Path(directory)


@pytest.fixture()
def install_saver(monkeypatch: pytest.MonkeyPatch):
    """Patch ``Checkpointers.open_loop_affine`` to yield the requested saver."""

    def _install(saver: Any) -> list[Any]:
        opened: list[Any] = []

        @asynccontextmanager
        async def fake_open(config: Any, **_kwargs: Any):
            opened.append(config)
            yield saver

        monkeypatch.setattr(Checkpointers, "open_loop_affine", fake_open)
        return opened

    return _install


@pytest.fixture()
def make_store(tmp_path: Path, install_saver):
    def _make(
        rows: list[SimpleNamespace] | None = None,
        *,
        policy: str | None = "auto",
        copy_raises: bool = True,
    ) -> tuple[CheckpointSessionStore, SessionIndex, FakeSaver]:
        saver = FakeSaver(rows, copy_raises=copy_raises)
        install_saver(saver)
        index = SessionIndex(tmp_path / "data" / "sessions.json")
        store = CheckpointSessionStore(index, config_path=tmp_path / "missing.yml", policy=policy)
        return store, index, saver

    return _make


@pytest.mark.asyncio
async def test_session_index_round_trip(tmp_path: Path):
    path = tmp_path / "data" / "sessions.json"
    index = SessionIndex(path)
    record = SessionRecord(
        session_id="s1",
        cwd="/work",
        additional_directories=("/extra",),
        title="A title",
        mode="agent",
        config_values={"clarification_format": "markdown"},
    )
    await index.upsert(record)
    stored = await index.get("s1")
    assert stored is not None
    assert stored.cwd == "/work"
    assert stored.additional_directories == ("/extra",)
    assert stored.config_values == {"clarification_format": "markdown"}
    assert stored.updated_at is not None
    assert datetime.fromisoformat(stored.updated_at).tzinfo == UTC
    assert record.updated_at is None  # frozen record stayed immutable

    reopened = SessionIndex(path)
    assert await reopened.get("s1") == stored
    assert isinstance(json.loads(path.read_text()), dict)
    await index.close()
    await reopened.close()


@pytest.mark.asyncio
async def test_session_index_cwd_filter_and_cursor(tmp_path: Path):
    index = SessionIndex(tmp_path / "sessions.json")
    for sid, cwd in [("a", "/one"), ("b", "/two"), ("c", "/one"), ("d", "/two")]:
        await index.upsert(SessionRecord(session_id=sid, cwd=cwd))

    page = await index.list(limit=2)
    assert [r.session_id for r in page.sessions] == ["a", "b"]
    assert page.next_cursor == "b"
    second = await index.list(cursor=page.next_cursor, limit=2)
    assert [r.session_id for r in second.sessions] == ["c", "d"]
    assert second.next_cursor is None

    first = await index.list(cwd="/one", limit=1)
    assert [r.session_id for r in first.sessions] == ["a"]
    assert first.next_cursor == "a"
    rest = await index.list(cwd="/one", cursor=first.next_cursor, limit=1)
    assert [r.session_id for r in rest.sessions] == ["c"]
    assert rest.next_cursor is None
    assert (await index.list(limit=0)).sessions == ()
    await index.close()


@pytest.mark.asyncio
async def test_in_memory_store_copy_and_history(tmp_path: Path):
    history = [
        HistoryEntry(kind="user", text="hello"),
        HistoryEntry(kind="tool_call", title="read", tool_call_id="t1"),
    ]
    store = InMemorySessionStore(histories={"s1": history})
    await store.upsert_record(SessionRecord(session_id="s1", cwd="/a", title="T", mode="ask"))
    record = await store.get_record("s1")
    assert record is not None and record.title == "T" and record.updated_at

    page = await store.list_sessions(cwd="/a", cursor=None, limit=10)
    assert [r.session_id for r in page.sessions] == ["s1"]
    assert page.next_cursor is None
    assert (await store.list_sessions(cwd="/other", cursor=None, limit=10)).sessions == ()

    await store.copy_session("s1", "s2")
    copied = await store.get_record("s2")
    assert copied is not None
    assert copied.session_id == "s2" and copied.cwd == "/a" and copied.mode == "ask"
    assert await store.read_history("s2") == history
    replayed = await store.read_history("s2")
    replayed.append(HistoryEntry(kind="agent", text="extra"))
    assert await store.read_history("s2") == history
    assert store.available and await store.ensure_open()

    indexed = InMemorySessionStore(index=SessionIndex(tmp_path / "sessions.json"))
    await indexed.upsert_record(SessionRecord(session_id="x", cwd="/a"))
    assert await indexed.get_record("x") is not None
    await indexed.close()
    await store.close()
    assert not store.available


@pytest.mark.asyncio
async def test_checkpoint_store_dedupe_order_and_cursor(make_store):
    rows = [
        _row("a", "0009", "2024-01-05T00:00:00+00:00"),
        _row("a", "0008", "2024-01-01T00:00:00+00:00"),
        _row("b", "0007", "2024-01-04T00:00:00+00:00"),
        _row("c", "0006", "2024-01-03T00:00:00+00:00"),
        _row("d", "0005", "2024-01-02T00:00:00+00:00"),
    ]
    store, index, saver = make_store(rows)
    for sid in ("a", "b", "c", "d"):
        await index.upsert(SessionRecord(session_id=sid, cwd="/work/a", title=sid.upper()))
    assert store.available
    assert await store.ensure_open()

    page = await store.list_sessions(cwd=None, cursor=None, limit=2)
    assert [r.session_id for r in page.sessions] == ["a", "b"]
    assert page.sessions[0].updated_at == "2024-01-05T00:00:00+00:00"
    assert page.sessions[0].title == "A"  # index metadata survives the join
    # The cursor names its ordering so the store can refuse to continue a
    # checkpoint-ordered page from a different source.
    assert page.next_cursor == "ckpt:0007"
    assert saver.alist_calls[0] == {
        "config": None,
        "filter": None,
        "before": None,
        "limit": 3,
    }

    second = await store.list_sessions(cwd=None, cursor=page.next_cursor, limit=2)
    assert [r.session_id for r in second.sessions] == ["c", "d"]
    assert second.next_cursor is None
    assert {"configurable": {"checkpoint_id": "0007"}} in [
        call["before"] for call in saver.alist_calls
    ]
    assert await store.ensure_open() is True
    await store.close()
    assert not store.available


@pytest.mark.asyncio
async def test_checkpoint_store_keeps_one_cursor_algebra(make_store, monkeypatch):
    rows = [
        _row("a", "0003", "2024-01-03T00:00:00+00:00"),
        _row("b", "0002", "2024-01-02T00:00:00+00:00"),
        _row("c", "0001", "2024-01-01T00:00:00+00:00"),
    ]
    store, index, saver = make_store(rows)
    for sid in ("a", "b", "c"):
        await index.upsert(SessionRecord(session_id=sid, cwd="/work/a", title=sid))
    assert await store.ensure_open()

    # An untagged position from an older client is still a checkpoint position.
    legacy = await store.list_sessions(cwd=None, cursor="0003", limit=1)
    assert [r.session_id for r in legacy.sessions] == ["b"]
    assert legacy.next_cursor == "ckpt:0002"

    async def unavailable() -> bool:
        return False

    monkeypatch.setattr(store, "ensure_open", unavailable)
    # A checkpoint-ordered page cannot be continued from the index: the
    # ordering behind the cursor is gone, so the store refuses instead of
    # silently skipping or reordering sessions.
    with pytest.raises(SessionStoreDegradedError):
        await store.list_sessions(cwd=None, cursor="ckpt:0003", limit=1)
    with pytest.raises(SessionStoreDegradedError):
        await store.list_sessions(cwd=None, cursor="0003", limit=1)

    # Only a fresh listing may degrade, and it says so with an index cursor.
    degraded = await store.list_sessions(cwd=None, cursor=None, limit=1)
    assert degraded.next_cursor is not None and degraded.next_cursor.startswith("sess:")
    await store.close()


@pytest.mark.asyncio
async def test_checkpoint_store_degraded_listing_continues_on_the_index(
    make_store, monkeypatch: pytest.MonkeyPatch
):
    rows = [
        _row("a", "0003", "2024-01-03T00:00:00+00:00"),
        _row("b", "0002", "2024-01-02T00:00:00+00:00"),
        _row("c", "0001", "2024-01-01T00:00:00+00:00"),
    ]
    store, index, saver = make_store(rows)
    for sid in ("a", "b", "c"):
        await index.upsert(SessionRecord(session_id=sid, cwd="/work/a", title=sid))
    assert await store.ensure_open()

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("checkpointer offline")

    monkeypatch.setattr(saver, "alist", broken)
    # Mid-pagination the failure is surfaced, never papered over.
    with pytest.raises(SessionStoreDegradedError):
        await store.list_sessions(cwd=None, cursor="ckpt:0003", limit=1)
    # A fresh listing falls back to the index and tags its cursor.
    first = await store.list_sessions(cwd=None, cursor=None, limit=1)
    assert first.next_cursor is not None and first.next_cursor.startswith("sess:")
    first_ids = [r.session_id for r in first.sessions]
    monkeypatch.undo()

    # An index cursor stays on the index ordering even once checkpoints are
    # back, so the second page continues the first instead of restarting it.
    second = await store.list_sessions(cwd=None, cursor=first.next_cursor, limit=2)
    assert [r.session_id for r in second.sessions]
    assert not {r.session_id for r in second.sessions} & set(first_ids)
    await store.close()


@pytest.mark.asyncio
async def test_checkpoint_store_cwd_filter_and_index_join(make_store):
    rows = [
        _row("a", "0003", "2024-01-03T00:00:00+00:00", workspace="/one"),
        _row("b", "0002", "2024-01-02T00:00:00+00:00", workspace="/one"),
        _row("c", "0001", "2024-01-01T00:00:00+00:00", workspace="/two"),
    ]
    store, index, saver = make_store(rows)
    await index.upsert(SessionRecord(session_id="a", cwd="/one"))
    await index.upsert(SessionRecord(session_id="b", cwd="/two"))  # filter semantic mismatch
    await index.upsert(SessionRecord(session_id="c", cwd="/two"))

    page = await store.list_sessions(cwd="/one", cursor=None, limit=10)
    assert [r.session_id for r in page.sessions] == ["a"]
    assert saver.alist_calls[0]["filter"] == {"workspace": "/one"}
    # Threads without an index record are not invented.
    store2, _index2, _saver2 = make_store([_row("z", "0004", "2024-01-04T00:00:00+00:00")])
    empty = await store2.list_sessions(cwd=None, cursor=None, limit=10)
    assert empty.sessions == ()
    await store.close()
    await store2.close()


@pytest.mark.asyncio
async def test_checkpoint_store_read_history_is_tolerant(make_store):
    ai = SimpleNamespace(
        type="ai",
        content=[{"type": "text", "text": "on it"}, {"type": "image_url", "image_url": {}}],
        tool_calls=[{"name": "read", "args": {"path": "/a"}, "id": "t1"}],
    )
    messages: list[Any] = [
        {"type": "human", "content": "hello"},
        ai,
        json.dumps(
            {
                "lc": 1,
                "type": "constructor",
                "id": ["langchain", "schema", "messages", "ToolMessage"],
                "kwargs": {"content": "done", "tool_call_id": "t1"},
            }
        ),
        {"type": "human", "content": "hello"},  # duplicate payload
        {"type": "system", "content": "ignore me"},
        "not-a-message",
    ]
    writes: list[Any] = [
        ("task", "messages", {"type": "human", "content": "from write"}),
        SimpleNamespace(channel="messages", value=ai),  # duplicate of a channel message
        ("task", "other", {"type": "human", "content": "not messages"}),
    ]
    row = _row("s1", "0001", "2024-01-01T00:00:00+00:00", messages=messages, pending_writes=writes)
    store, _index, _saver = make_store([row])

    entries = await store.read_history("s1")
    assert [(e.kind, e.text) for e in entries] == [
        ("user", "hello"),
        ("agent", "on it"),
        ("tool_call", None),
        ("tool_result", "done"),
        ("user", "from write"),
    ]
    tool_calls = [e for e in entries if e.kind == "tool_call"]
    assert len(tool_calls) == 1
    assert tool_calls[0].title == "read" and tool_calls[0].raw_input == {"path": "/a"}
    assert tool_calls[0].tool_call_id == "t1"
    assert entries[3].tool_call_id == "t1"
    assert all(e.timestamp == "2024-01-01T00:00:00+00:00" for e in entries)
    assert await store.read_history("missing") == []
    await store.close()


@pytest.mark.asyncio
async def test_checkpoint_store_copy_fallback(make_store):
    row = _row(
        "src",
        "0001",
        "2024-01-01T00:00:00+00:00",
        messages=[{"type": "human", "content": "hi"}],
        channel_versions={"messages": "v1"},
    )
    store, index, saver = make_store([row])
    await index.upsert(SessionRecord(session_id="src", cwd="/a", title="Source"))

    await store.copy_session("src", "dst")
    assert saver.copy_calls == [("src", "dst")]
    assert len(saver.aput_calls) == 1
    put = saver.aput_calls[0]
    assert put["config"] == {"configurable": {"thread_id": "dst", "checkpoint_ns": ""}}
    assert put["checkpoint"] == row.checkpoint
    assert put["metadata"] == row.metadata
    assert put["new_versions"] == {"messages": "v1"}
    target = await saver.aget_tuple({"configurable": {"thread_id": "dst"}})
    assert target is not None and target.checkpoint == row.checkpoint
    record = await index.get("dst")
    assert record is not None and record.session_id == "dst" and record.cwd == "/a"
    assert (await index.get("src")).title == "Source"
    await store.close()


@pytest.mark.asyncio
async def test_checkpoint_store_copy_uses_acopy_thread_when_available(make_store):
    store, index, saver = make_store(
        [_row("src", "0001", "2024-01-01T00:00:00+00:00")], copy_raises=False
    )
    await index.upsert(SessionRecord(session_id="src", cwd="/a"))
    await store.copy_session("src", "dst")
    assert saver.copy_calls == [("src", "dst")]
    assert saver.aput_calls[-1]["config"]["configurable"]["thread_id"] == "dst"
    assert await index.get("dst") is not None
    await store.close()


@pytest.mark.asyncio
async def test_checkpoint_store_degrades_without_saver(tmp_path: Path, install_saver):
    install_saver(None)
    index = SessionIndex(tmp_path / "sessions.json")
    store = CheckpointSessionStore(index, config_path=tmp_path / "missing.yml", policy="auto")
    await index.upsert(SessionRecord(session_id="s1", cwd="/a"))
    assert await store.ensure_open() is False
    assert not store.available
    page = await store.list_sessions(cwd="/a", cursor=None, limit=10)
    assert [r.session_id for r in page.sessions] == ["s1"]
    assert await store.read_history("s1") == []
    await store.copy_session("s1", "s2")
    assert await index.get("s2") is not None
    assert await store.get_record("s2") is not None
    await store.upsert_record(SessionRecord(session_id="s3", cwd="/a"))
    assert (await store.get_record("s3")).cwd == "/a"
    await store.close()


@pytest.mark.asyncio
async def test_checkpoint_store_policy_off_never_opens(tmp_path: Path, install_saver):
    opened = install_saver(FakeSaver())
    index = SessionIndex(tmp_path / "sessions.json")
    store = CheckpointSessionStore(index, config_path=None, policy="off")
    assert not store.available
    assert await store.ensure_open() is False
    assert opened == []
    assert (await store.list_sessions(cwd=None, cursor=None, limit=10)).sessions == ()
    await store.close()


@pytest.mark.asyncio
async def test_builder_attaches_store_and_backend_closes_it(tmp_path: Path):
    store = InMemorySessionStore()
    backend = IsolatingBackendBuilder.build(
        object, home=tmp_path, session_store=store, checkpointer_policy="auto"
    )
    assert backend.session_store is store
    await backend.shutdown()
    assert not store.available
    assert ExportedStore is CheckpointSessionStore
    assert hasattr(store, "list_sessions")


@pytest.mark.asyncio
async def test_builder_default_store_uses_flowjet_home(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FLOWJET_HOME", str(tmp_path))
    backend = IsolatingBackendBuilder.build(object, checkpointer_policy="auto")
    assert isinstance(backend.session_store, CheckpointSessionStore)
    assert backend.session_store._index._path == tmp_path / "data" / "sessions.json"
    await backend.shutdown()

    # An empty FLOWJET_HOME is "unset": fall back to the default home rather
    # than resolving ``data/sessions.json`` against the process cwd.
    default_home = tmp_path / "default"
    monkeypatch.setenv("FLOWJET_HOME", "")
    monkeypatch.setattr("flowjet.home.DEFAULT_FLOWJET_HOME", str(default_home))
    backend = IsolatingBackendBuilder.build(object, checkpointer_policy="auto")
    assert isinstance(backend.session_store, CheckpointSessionStore)
    assert backend.session_store._index._path == default_home / "data" / "sessions.json"
    await backend.shutdown()
