"""Session metadata types, store protocol, and the flowjet-owned session index.

The index is the single source of truth for metadata that is *not* graph state
(cwd, additional directories, title, mode, config values). Checkpoint state
supplies conversation history and ordering; see
:mod:`flowjet.core.runtime.isolation.session_store`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import tempfile
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

logger = logging.getLogger(__name__)

#: Opaque listing-cursor prefixes. A cursor names the ordering it continues:
#: ``ckpt:`` a checkpoint position (checkpointer-backed listing), ``sess:`` a
#: session id (index-only listing). The two must never be swapped.
CHECKPOINT_CURSOR_PREFIX = "ckpt:"
INDEX_CURSOR_PREFIX = "sess:"


class SessionStoreDegradedError(Exception):
    """A listing cannot continue the ordering its cursor was issued under."""


def encode_cursor(prefix: str, position: str) -> str:
    """Tag ``position`` with the cursor algebra that produced it."""
    return f"{prefix}{position}"


def decode_cursor(cursor: str | None) -> tuple[str | None, str | None]:
    """Split a listing cursor into ``(kind, position)``.

    ``kind`` is ``"checkpoint"`` or ``"index"``. An untagged value is treated
    as a checkpoint position (the format earlier builds issued); ``None``
    yields ``(None, None)``.
    """
    if cursor is None:
        return None, None
    if cursor.startswith(INDEX_CURSOR_PREFIX):
        return "index", cursor[len(INDEX_CURSOR_PREFIX) :]
    if cursor.startswith(CHECKPOINT_CURSOR_PREFIX):
        return "checkpoint", cursor[len(CHECKPOINT_CURSOR_PREFIX) :]
    return "checkpoint", cursor


def _utc_now() -> str:
    """ISO-8601 UTC timestamp for index writes."""
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True, slots=True)
class SessionRecord:
    session_id: str
    cwd: str
    additional_directories: tuple[str, ...] = ()
    title: str | None = None
    updated_at: str | None = None
    mode: str | None = None
    config_values: dict[str, str | bool] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SessionPage:
    sessions: tuple[SessionRecord, ...]
    next_cursor: str | None = None


@dataclass(frozen=True, slots=True)
class HistoryEntry:
    kind: Literal["user", "agent", "thought", "tool_call", "tool_result", "plan"]
    text: str | None = None
    tool_call_id: str | None = None
    title: str | None = None
    status: str | None = None
    raw_input: Any | None = None
    raw_output: Any | None = None
    timestamp: str | None = None


class SessionStore(Protocol):
    async def list_sessions(
        self, *, cwd: str | None, cursor: str | None, limit: int
    ) -> SessionPage: ...
    async def read_history(self, session_id: str) -> list[HistoryEntry]: ...
    async def copy_session(self, source_id: str, target_id: str) -> None: ...


def _record_from_dict(session_id: str, data: dict[str, Any]) -> SessionRecord | None:
    """Coerce one index entry, skipping anything that cannot be trusted."""
    cwd = data.get("cwd")
    if not isinstance(session_id, str) or not isinstance(cwd, str):
        return None
    directories = data.get("additional_directories") or ()
    values = data.get("config_values") or {}
    return SessionRecord(
        session_id=session_id,
        cwd=cwd,
        additional_directories=(
            tuple(str(d) for d in directories) if isinstance(directories, list | tuple) else ()
        ),
        title=data.get("title") if isinstance(data.get("title"), str) else None,
        updated_at=data.get("updated_at") if isinstance(data.get("updated_at"), str) else None,
        mode=data.get("mode") if isinstance(data.get("mode"), str) else None,
        config_values=dict(values) if isinstance(values, dict) else {},
    )


class SessionIndex:
    """JSON-file registry of :class:`SessionRecord`, guarded by an asyncio lock.

    Records are loaded lazily and written through on every ``upsert`` —
    atomically, via a sibling temporary file and :func:`os.replace`, so an
    interrupted write never leaves a truncated index behind. A missing file
    starts an empty index; a malformed one is reported and also starts empty
    rather than bricking the server. :meth:`list` cursors are plain
    ``session_id`` strings for this index only; the checkpointer-backed store
    in :mod:`flowjet.core.runtime.isolation.session_store` issues tagged
    cursors on the wire (see :func:`encode_cursor`). The lock serializes one
    event loop, not several processes: one writer per index file.
    """

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._lock = asyncio.Lock()
        self._records: dict[str, SessionRecord] | None = None
        self._dirty = False

    def _load(self) -> dict[str, SessionRecord]:
        if self._records is not None:
            return self._records
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw = {}
        except (OSError, ValueError):
            logger.warning(
                "Session index %s is unreadable; starting empty", self._path, exc_info=True
            )
            raw = {}
        payload = raw.get("sessions") if isinstance(raw, dict) else None
        items: Any = payload if payload is not None else raw
        if isinstance(items, list):
            entries = [(str(i), d) for i, d in enumerate(items) if isinstance(d, dict)]
            entries = [(d.get("session_id", i), d) for i, d in entries]
        elif isinstance(items, dict):
            entries = list(items.items())
        else:
            entries = []
        records: dict[str, SessionRecord] = {}
        for session_id, data in entries:
            if not isinstance(session_id, str) or not isinstance(data, dict):
                continue
            record = _record_from_dict(session_id, data)
            if record is not None:
                records[session_id] = record
        self._records = records
        return records

    def _flush(self) -> None:
        if not self._dirty or self._records is None:
            return
        payload = json.dumps(
            {sid: asdict(record) for sid, record in self._records.items()}, ensure_ascii=False
        )
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # Same-directory temp file + rename: readers see either the previous
        # index or the complete new one, never a half-written file. A failed
        # write keeps ``_dirty`` set and propagates, so the next close retries
        # and the caller learns the record was not persisted.
        fd, tmp_name = tempfile.mkstemp(
            dir=self._path.parent, prefix=f".{self._path.name}.", suffix=".tmp"
        )
        handle = None
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
            with handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self._path)
        except BaseException:
            if handle is None:
                os.close(fd)  # ``fdopen`` failed before taking ownership
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise
        self._dirty = False

    async def get(self, session_id: str) -> SessionRecord | None:
        async with self._lock:
            return self._load().get(session_id)

    async def upsert(self, record: SessionRecord) -> None:
        async with self._lock:
            records = self._load()
            stamped = replace(record, updated_at=_utc_now())
            records[stamped.session_id] = stamped
            self._dirty = True
            self._flush()

    async def list(
        self,
        *,
        cwd: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> SessionPage:
        async with self._lock:
            matches = sorted(
                (
                    record
                    for record in self._load().values()
                    if (cwd is None or record.cwd == cwd)
                    and (cursor is None or record.session_id > cursor)
                ),
                key=lambda record: record.session_id,
            )
            page = matches[: max(limit, 0)]
            more = len(matches) > len(page)
            return SessionPage(tuple(page), page[-1].session_id if more and page else None)

    async def close(self) -> None:
        async with self._lock:
            self._flush()


class InMemorySessionStore:
    """Injectable test/development double; never the production default.

    ``index`` may be supplied to share the real JSON index; otherwise records
    are kept in a dict. Histories are always in-memory copies of the supplied
    entries.
    """

    def __init__(
        self,
        index: SessionIndex | None = None,
        histories: dict[str, list[HistoryEntry]] | None = None,
    ) -> None:
        self._index = index
        self._records: dict[str, SessionRecord] = {}
        self._histories: dict[str, list[HistoryEntry]] = {
            key: list(entries) for key, entries in (histories or {}).items()
        }
        self._closed = False

    @property
    def available(self) -> bool:
        return not self._closed

    async def ensure_open(self) -> bool:
        return not self._closed

    async def list_sessions(
        self,
        *,
        cwd: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> SessionPage:
        if self._index is not None:
            return await self._index.list(cwd=cwd, cursor=cursor, limit=limit)
        matches = sorted(
            (
                record
                for record in self._records.values()
                if (cwd is None or record.cwd == cwd)
                and (cursor is None or record.session_id > cursor)
            ),
            key=lambda record: record.session_id,
        )
        page = matches[: max(limit, 0)]
        more = len(matches) > len(page)
        return SessionPage(tuple(page), page[-1].session_id if more and page else None)

    async def read_history(self, session_id: str) -> list[HistoryEntry]:
        return list(self._histories.get(session_id, ()))

    async def copy_session(self, source_id: str, target_id: str) -> None:
        record = await self.get_record(source_id)
        if record is not None:
            await self.upsert_record(replace(record, session_id=target_id))
        self._histories[target_id] = await self.read_history(source_id)

    async def upsert_record(self, record: SessionRecord) -> None:
        stamped = replace(record, updated_at=_utc_now())
        if self._index is not None:
            await self._index.upsert(stamped)
        else:
            self._records[stamped.session_id] = stamped

    async def get_record(self, session_id: str) -> SessionRecord | None:
        if self._index is not None:
            return await self._index.get(session_id)
        return self._records.get(session_id)

    async def close(self) -> None:
        if self._index is not None:
            await self._index.close()
        self._closed = True


__all__ = [
    "CHECKPOINT_CURSOR_PREFIX",
    "HistoryEntry",
    "INDEX_CURSOR_PREFIX",
    "InMemorySessionStore",
    "SessionIndex",
    "SessionPage",
    "SessionRecord",
    "SessionStore",
    "SessionStoreDegradedError",
    "decode_cursor",
    "encode_cursor",
]
