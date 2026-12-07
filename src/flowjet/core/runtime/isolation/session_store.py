"""Portable checkpointer-backed session store for surfaces (HTTP/ACP).

Opens one *read* handle with :meth:`~flowjet.core.agent.workspace.Checkpointers.open_loop_affine`
on the calling event loop; worker-owned checkpointers are never touched. Only
``alist`` / ``aget_tuple`` / ``aput`` / ``acopy_thread`` are used, so both
supported durability backends (sqlite, postgresql) work without store-specific
SQL.

``alist`` is checkpoint-scoped and ordered by ``checkpoint_id DESC``: threads
are deduplicated here, ordering comes from ``checkpoint["ts"]``, and cursors
are tagged with the algebra that issued them (``ckpt:`` a checkpoint position,
``sess:`` a session id from an index-only page), so a page is never continued
under the other ordering. Metadata comes from the flowjet-owned
:class:`~flowjet.core.sessions.SessionIndex`.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from flowjet.core.sessions import (
    CHECKPOINT_CURSOR_PREFIX,
    INDEX_CURSOR_PREFIX,
    HistoryEntry,
    SessionIndex,
    SessionPage,
    SessionRecord,
    SessionStoreDegradedError,
    decode_cursor,
    encode_cursor,
)

logger = logging.getLogger(__name__)

_HistoryKind = Literal["user", "agent", "thought", "tool_call", "tool_result", "plan"]

_KIND_BY_TYPE: dict[str, _HistoryKind] = {
    "human": "user",
    "user": "user",
    "humanmessage": "user",
    "humanmessagechunk": "user",
    "ai": "agent",
    "agent": "agent",
    "assistant": "agent",
    "aimessage": "agent",
    "aimessagechunk": "agent",
    "tool": "tool_result",
    "toolmessage": "tool_result",
    "toolmessagechunk": "tool_result",
    "function": "tool_result",
    "functionmessage": "tool_result",
}


def _tuple_field(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _configurable(config: Any) -> dict[str, Any]:
    value = config.get("configurable") if isinstance(config, dict) else None
    return value if isinstance(value, dict) else {}


def _checkpoint_id(config: Any) -> str | None:
    value = _configurable(config).get("checkpoint_id")
    return str(value) if value is not None else None


def _thread_id(config: Any) -> str | None:
    value = _configurable(config).get("thread_id")
    return str(value) if value is not None else None


def _parse_ts(value: Any) -> datetime | None:
    """Parse a checkpoint ``ts`` (datetime or ISO-8601 string) into UTC."""
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def _iso_ts(value: Any) -> str | None:
    parsed = _parse_ts(value)
    if parsed is not None:
        return parsed.isoformat()
    return value if isinstance(value, str) and value else None


def _sort_ts(value: Any) -> float:
    parsed = _parse_ts(value)
    return parsed.timestamp() if parsed is not None else 0.0


@dataclass(frozen=True, slots=True)
class _Head:
    session_id: str
    updated_at: str | None
    key: tuple[float, str]


def _message_dict(value: Any) -> dict[str, Any] | None:
    """Normalize dicts, serialized payloads, and message objects to a mapping."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if isinstance(value, dict):
        kwargs = value.get("kwargs")
        if isinstance(kwargs, dict):
            data = dict(kwargs)
            identifier = value.get("id")
            if isinstance(identifier, list | tuple) and identifier:
                data.setdefault("type", str(identifier[-1]))
            return data
        return value
    if value is None or isinstance(value, int | float | bool):
        return None
    return {
        "type": getattr(value, "type", None) or type(value).__name__,
        "content": getattr(value, "content", None),
        "tool_calls": getattr(value, "tool_calls", None),
        "tool_call_id": getattr(value, "tool_call_id", None),
        "name": getattr(value, "name", None),
        "status": getattr(value, "status", None),
    }


#: Persisted tool-message status (langchain ``ToolMessage.status``) → ACP status.
_TOOL_STATUS_BY_VALUE = {"success": "completed", "error": "failed"}


def _tool_status(value: Any) -> str | None:
    """Map a persisted tool-message status; ``None`` when it was not recorded."""
    return _TOOL_STATUS_BY_VALUE.get(str(value).lower()) if value is not None else None


def _block_text(block: Any) -> str | None:
    if isinstance(block, str):
        return block
    if isinstance(block, dict):
        text = block.get("text")
        if isinstance(text, str):
            return text
        return _block_text(block.get("content"))
    return None


def _content_text(content: Any) -> str | None:
    """Flatten text blocks only — never stringify structured or image content."""
    if isinstance(content, str):
        return content
    if isinstance(content, list | tuple):
        parts = [part for part in (_block_text(b) for b in content) if part]
        return "\n".join(parts) if parts else None
    return _block_text(content)


def _fingerprint(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        return f"{type(value).__name__}:{id(value)}"


def _tool_call_data(call: Any) -> dict[str, Any] | None:
    if isinstance(call, dict):
        function = call.get("function")
        if isinstance(function, dict):
            return {
                "name": function.get("name"),
                "args": function.get("arguments"),
                "id": call.get("id"),
            }
        return dict(call)
    if call is None or isinstance(call, str):
        return None
    return {
        "name": getattr(call, "name", None),
        "args": getattr(call, "args", None),
        "id": getattr(call, "id", None),
    }


def _message_entries(message: Any, *, timestamp: str | None, seen: set[str]) -> list[HistoryEntry]:
    data = _message_dict(message)
    if data is None:
        return []
    key = _fingerprint(data)
    if key in seen:
        return []
    seen.add(key)
    role = str(data.get("type") or "").lower()
    kind = _KIND_BY_TYPE.get(role)
    if kind is None:
        return []
    content = data.get("content")
    text = _content_text(content)
    calls = data.get("tool_calls")
    calls = calls if isinstance(calls, list | tuple) else []
    entries: list[HistoryEntry] = []
    if text or not calls:
        entries.append(
            HistoryEntry(
                kind=kind,
                text=text,
                tool_call_id=(
                    str(data["tool_call_id"])
                    if data.get("tool_call_id") is not None and kind == "tool_result"
                    else None
                ),
                title=str(data["name"]) if kind == "tool_result" and data.get("name") else None,
                status=_tool_status(data.get("status")) if kind == "tool_result" else None,
                raw_output=content if not isinstance(content, str) else None,
                timestamp=timestamp,
            )
        )
    for call in calls:
        call_data = _tool_call_data(call)
        if call_data is None:
            continue
        entries.append(
            HistoryEntry(
                kind="tool_call",
                tool_call_id=(str(call_data["id"]) if call_data.get("id") is not None else None),
                title=str(call_data["name"]) if call_data.get("name") else None,
                raw_input=call_data.get("args"),
                timestamp=timestamp,
            )
        )
    return entries


def _pending_messages(writes: Any) -> list[Any]:
    messages: list[Any] = []
    if writes is None or isinstance(writes, str | bytes):
        return messages
    try:
        iterator = iter(writes)
    except TypeError:
        return messages
    for write in iterator:
        if isinstance(write, list | tuple) and len(write) >= 3:
            channel, value = write[1], write[2]
        else:
            channel, value = _tuple_field(write, "channel"), _tuple_field(write, "value")
        if channel != "messages":
            continue
        if isinstance(value, list | tuple) and len(value) == 2 and isinstance(value[1], dict):
            value = value[0]  # (message, metadata) write shape
        if isinstance(value, list | tuple):
            messages.extend(value)
        else:
            messages.append(value)
    return messages


def _new_versions(checkpoint: Any) -> dict[str, Any]:
    """Channel versions for non-primitive values (postgres blob writes need them)."""
    if not isinstance(checkpoint, dict):
        return {}
    versions = checkpoint.get("channel_versions") or {}
    values = checkpoint.get("channel_values") or {}
    if not isinstance(versions, dict) or not isinstance(values, dict):
        return {}
    return {
        key: version
        for key, version in versions.items()
        if key in values and not isinstance(values[key], str | int | float | bool | type(None))
    }


class CheckpointSessionStore:
    """Persisted session reads over a lazily opened, loop-local saver handle."""

    def __init__(
        self,
        index: SessionIndex,
        *,
        config_path: str | Path | None,
        policy: str | None,
        pool_max_size: int | None = None,
        pool_owners: int = 1,
    ) -> None:
        self._index = index
        self._config_path = config_path
        self._policy = policy
        self._pool_max_size = pool_max_size
        self._pool_owners = max(1, int(pool_owners))
        self._lock = asyncio.Lock()
        self._cm: Any | None = None
        self._saver: Any | None = None
        self._opened = False
        self._failed = False
        self._closed = False

    @property
    def available(self) -> bool:
        from flowjet.core.agent.workspace import checkpointer_policy_enabled

        return (
            checkpointer_policy_enabled(self._policy)
            and not self._failed
            and not self._closed
            and (not self._opened or self._saver is not None)
        )

    async def ensure_open(self) -> bool:
        """Open the independent handle once, on the calling event loop."""
        from flowjet.core.agent.workspace import Checkpointers, checkpointer_policy_enabled

        if not checkpointer_policy_enabled(self._policy) or self._closed:
            return False
        async with self._lock:
            if self._failed:
                return False
            if self._opened:
                return self._saver is not None
            self._opened = True
            try:
                from flowjet.core.agent.config import FlowJetConfigLoader
                from flowjet.core.backend_config import resolve_backend
                from flowjet.core.modes import Surface

                backend = resolve_backend(Surface.SERVER)
                try:
                    config = FlowJetConfigLoader.load(self._config_path, backend=backend)
                except FileNotFoundError:
                    config = FlowJetConfigLoader.default(backend)
                from flowjet.core.agent.workspace import derive_owner_pool_max_size

                max_size = self._pool_max_size
                if max_size is None or max_size <= 0:
                    max_size = derive_owner_pool_max_size(config, owners=self._pool_owners)
                cm = Checkpointers.open_loop_affine(
                    config, owner="server:session-store", max_size=max_size
                )
                saver = await cm.__aenter__()
            except Exception:  # noqa: BLE001 - persistence is degraded, not fatal
                self._failed = True
                logger.warning(
                    "Session checkpointer unavailable; falling back to the session index",
                    exc_info=True,
                )
                return False
            self._cm = cm
            self._saver = saver
            return saver is not None

    async def close(self) -> None:
        async with self._lock:
            cm, self._cm = self._cm, None
            self._saver = None
            self._closed = True
        try:
            if cm is not None:
                try:
                    await cm.__aexit__(None, None, None)
                except Exception:  # noqa: BLE001
                    logger.debug("Session checkpointer close failed", exc_info=True)
        finally:
            await self._index.close()

    async def _index_page(
        self, *, cwd: str | None, position: str | None, limit: int
    ) -> SessionPage:
        """Index-only listing; its cursor is tagged so it cannot resume checkpoints."""
        page = await self._index.list(cwd=cwd, cursor=position, limit=limit)
        next_cursor = (
            encode_cursor(INDEX_CURSOR_PREFIX, page.next_cursor) if page.next_cursor else None
        )
        return SessionPage(page.sessions, next_cursor)

    async def list_sessions(
        self,
        *,
        cwd: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> SessionPage:
        kind, position = decode_cursor(cursor)
        available = await self.ensure_open() and self._saver is not None
        if not available or kind == "index":
            # A checkpoint-ordered page cannot be continued from the index:
            # that would swap the cursor algebra under the client. Only a
            # fresh listing (or one already on index cursors) may degrade.
            if kind == "checkpoint":
                raise SessionStoreDegradedError(
                    "checkpoint-ordered listing is unavailable; restart without a cursor"
                )
            return await self._index_page(cwd=cwd, position=position, limit=limit)
        saver = self._saver
        assert saver is not None
        if limit <= 0:
            return SessionPage((), cursor)
        filter_ = {"workspace": cwd} if cwd is not None else None
        batch = limit + 1  # one extra checkpoint row to detect more
        max_scan = limit * 10 + 10
        heads: dict[str, _Head] = {}
        scanned = 0
        more = False
        progress = False
        while scanned < max_scan and len(heads) < limit:
            before = {"configurable": {"checkpoint_id": position}} if position else None
            consumed = 0
            extra = False
            try:
                async for item in saver.alist(None, before=before, filter=filter_, limit=batch):
                    if consumed >= batch - 1 or len(heads) >= limit:
                        extra = True
                        break
                    consumed += 1
                    scanned += 1
                    cid = _checkpoint_id(_tuple_field(item, "config"))
                    if cid is not None:
                        position = cid
                        progress = True
                    tid = _thread_id(_tuple_field(item, "config"))
                    if tid is None:
                        continue
                    checkpoint = _tuple_field(item, "checkpoint") or {}
                    ts = checkpoint.get("ts") if isinstance(checkpoint, dict) else None
                    key = (_sort_ts(ts), cid or "")
                    if tid not in heads or key > heads[tid].key:
                        heads[tid] = _Head(tid, _iso_ts(ts), key)
                if len(heads) >= limit and not extra:
                    # Filled the page exactly at the batch end: probe for more.
                    probe = {"configurable": {"checkpoint_id": position}} if position else None
                    async for _ in saver.alist(None, before=probe, filter=filter_, limit=1):
                        extra = True
                        break
            except Exception:  # noqa: BLE001 - never brick a first page
                if cursor is not None:
                    # Mid-pagination the ordering behind ``cursor`` is gone;
                    # continuing from the index would silently reorder/skip.
                    logger.warning(
                        "Session checkpoint listing failed mid-pagination", exc_info=True
                    )
                    raise SessionStoreDegradedError(
                        "checkpoint-ordered listing failed; restart without a cursor"
                    ) from None
                logger.warning("Session checkpoint listing failed; using the index", exc_info=True)
                return await self._index_page(cwd=cwd, position=None, limit=limit)
            more = extra
            if not more or len(heads) >= limit:
                break
        ordered = sorted(heads.values(), key=lambda head: head.key, reverse=True)
        sessions: list[SessionRecord] = []
        for head in ordered:
            record = await self._index.get(head.session_id)
            if record is None or (cwd is not None and record.cwd != cwd):
                continue
            sessions.append(replace(record, updated_at=head.updated_at or record.updated_at))
        next_cursor = (
            encode_cursor(CHECKPOINT_CURSOR_PREFIX, position)
            if more and progress and position
            else None
        )
        return SessionPage(tuple(sessions), next_cursor)

    async def read_history(self, session_id: str) -> list[HistoryEntry]:
        available = await self.ensure_open()
        if not available or self._saver is None:
            return []
        try:
            head = await self._saver.aget_tuple({"configurable": {"thread_id": session_id}})
        except Exception:  # noqa: BLE001 - no state means no replay
            logger.warning("Session history read failed for %s", session_id, exc_info=True)
            return []
        if head is None:
            return []
        checkpoint = _tuple_field(head, "checkpoint")
        if not isinstance(checkpoint, dict):
            return []
        values = checkpoint.get("channel_values")
        messages = values.get("messages") if isinstance(values, dict) else None
        if not isinstance(messages, list | tuple):
            messages = []
        timestamp = _iso_ts(checkpoint.get("ts"))
        seen: set[str] = set()
        entries: list[HistoryEntry] = []
        for message in [*messages, *_pending_messages(_tuple_field(head, "pending_writes"))]:
            entries.extend(_message_entries(message, timestamp=timestamp, seen=seen))
        return entries

    async def copy_session(self, source_id: str, target_id: str) -> None:
        await self.ensure_open()
        saver = self._saver
        if saver is not None:
            copied = False
            try:
                await saver.acopy_thread(source_id, target_id)
                copied = True
            except NotImplementedError:
                logger.debug("Checkpointer has no acopy_thread; copying the head checkpoint")
            except Exception:  # noqa: BLE001 - portable fallback below
                logger.warning(
                    "acopy_thread failed for %s; copying the head checkpoint",
                    source_id,
                    exc_info=True,
                )
            if not copied:
                head = await saver.aget_tuple({"configurable": {"thread_id": source_id}})
                if head is not None:
                    config = {
                        "configurable": {
                            "thread_id": target_id,
                            "checkpoint_ns": _configurable(_tuple_field(head, "config")).get(
                                "checkpoint_ns", ""
                            ),
                        }
                    }
                    await saver.aput(
                        config,
                        _tuple_field(head, "checkpoint"),
                        _tuple_field(head, "metadata") or {},
                        _new_versions(_tuple_field(head, "checkpoint")),
                    )
        record = await self._index.get(source_id)
        if record is not None:
            await self._index.upsert(replace(record, session_id=target_id))

    async def upsert_record(self, record: SessionRecord) -> None:
        await self._index.upsert(record)

    async def get_record(self, session_id: str) -> SessionRecord | None:
        return await self._index.get(session_id)


__all__ = ["CheckpointSessionStore"]
