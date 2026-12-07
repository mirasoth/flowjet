"""Per-connection session registry for the ACP surface (RFC-006 §6.1)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Literal

from acp.exceptions import RequestError

logger = logging.getLogger(__name__)

__all__ = ["SessionRegistry", "SessionState"]

#: ``tool_name -> "allow" | "deny"`` remembered from a client's session-scoped
#: permission answer (``allow_always`` / ``reject_always``).
ToolPolicy = Literal["allow", "deny"]


@dataclass(slots=True)
class SessionState:
    """State of one ACP session for the lifetime of one connection."""

    session_id: str
    cwd: str
    additional_directories: tuple[str, ...] = ()
    mode: str = "agent"
    config_values: dict[str, str | bool] = field(default_factory=dict)
    title: str | None = None
    emit_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    established: bool = False
    mode_pinned: bool = False
    run_id: str | None = None
    task: asyncio.Task[Any] | None = None
    in_flight: bool = False
    message_id: str | None = None
    tool_policy: dict[str, ToolPolicy] = field(default_factory=dict)


class SessionRegistry:
    """Registry keyed by session id, replacing ad-hoc per-connection sets."""

    def __init__(self) -> None:
        self._states: dict[str, SessionState] = {}

    def create(
        self,
        session_id: str,
        *,
        cwd: str,
        additional_directories: tuple[str, ...] = (),
        mode: str = "agent",
        config_values: dict[str, str | bool] | None = None,
        title: str | None = None,
    ) -> SessionState:
        state = SessionState(
            session_id=session_id,
            cwd=cwd,
            additional_directories=additional_directories,
            mode=mode,
            config_values=dict(config_values or {}),
            title=title,
        )
        self._states[session_id] = state
        return state

    def get(self, session_id: str) -> SessionState | None:
        return self._states.get(session_id)

    def require(self, session_id: str) -> SessionState:
        state = self._states.get(session_id)
        if state is None:
            raise RequestError.resource_not_found(uri=session_id)
        return state

    def ids(self) -> tuple[str, ...]:
        return tuple(self._states)

    def has_established(self) -> bool:
        return bool(self._states)

    async def release(self, session_id: str) -> None:
        """Cancel any in-flight turn and drop the in-memory state."""
        state = self._states.pop(session_id, None)
        if state is None:
            return
        task = state.task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - teardown must finish, but not silently
                logger.warning(
                    "session %s: cancelled turn ended with an error", session_id, exc_info=True
                )
