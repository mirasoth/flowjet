"""FlowJetAcpAgent — bridges the ACP ``Agent`` protocol to a RuntimeBackend.

Each ACP connection gets a fresh ``FlowJetAcpAgent`` (via the agent factory).
A per-connection :class:`SessionRegistry` owns session state; persisted thread
state and session metadata come from the optional ``SessionStore`` capability.

RFC-006 contract: every routed method is answered, every advertised capability
is implemented, and everything unsupported is rejected loudly.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, cast

from acp.exceptions import RequestError
from acp.meta import PROTOCOL_VERSION

from flowjet.core.events import (
    InterruptWaiting,
    Narration,
    OutputTextDelta,
    Progress,
    RunCompleted,
    RunFailed,
    RunRequest,
    RunStarted,
    RuntimeEvent,
    ToolCompleted,
    ToolStarted,
    UsageInfo,
)
from flowjet.core.ids import new_acp_id, new_message_id, short_hex
from flowjet.core.protocol import RuntimeBackend
from flowjet.core.sessions import (
    HistoryEntry,
    SessionRecord,
    SessionStore,
    SessionStoreDegradedError,
)
from flowjet.server import __version__ as flowjet_version
from flowjet.server.acp.helpers import (
    embedded_text_resource,
    plan_entry,
    resource_block,
    start_tool_call,
    text_block,
    tool_content,
    update_agent_message,
    update_agent_message_text,
    update_agent_thought,
    update_agent_thought_text,
    update_available_commands,
    update_current_mode,
    update_plan,
    update_tool_call,
    update_user_message,
)
from flowjet.server.acp.session import SessionRegistry, SessionState
from flowjet.server.clarification import (
    CLARIFICATION_URI_PREFIX,
    ClarificationFormat,
    build_clarification_payload,
    clarification_json_text,
    render_clarification_markdown,
)

if TYPE_CHECKING:
    from acp import Client

logger = logging.getLogger(__name__)

__all__ = ["FlowJetAcpAgent", "build_acp_agent_factory"]


_MODES = ("agent", "ask")
_CONFIG_ID = "clarification_format"
_CONFIG_VALUES = ("markdown", "json", "both")
_TITLE_LIMIT = 72
_EXTENSION_NAMESPACE = "flowjet/"
_TOOL_STATUSES = ("pending", "in_progress", "completed", "failed")
# langgraph routes ``Command(resume=...)`` by interrupt id only when every key
# is one of its xxh3-128 ids; any other dict is handed to the single pending
# interrupt verbatim, and the host reads a value without ``decisions`` as
# "approve everything". Must match ``langgraph.pregel._utils.is_xxh3_128_hexdigest``.
_INTERRUPT_ID = re.compile(r"[0-9a-f]{32}")


class _ReplayIds:
    """Stable ids for replayed tool calls that were persisted without one.

    Synthetic ids are minted once per replayed call and handed out again to
    the result that follows it, so a client can correlate the pair.
    """

    def __init__(self) -> None:
        self._pending: list[str] = []
        self._last = ""

    def for_call(self) -> str:
        self._last = short_hex()
        self._pending.append(self._last)
        return self._last

    def for_result(self) -> str:
        return self._pending.pop(0) if self._pending else self._last or short_hex()


@contextlib.asynccontextmanager
async def _closing(stream: AsyncIterator[RuntimeEvent]) -> AsyncIterator[None]:
    """Close a run stream when it is left unfinished.

    Runtime streams are async generators, whose ``aclose`` runs the backend's
    workspace commit and releases its admission slot. Closing here, on the
    paths that stop reading early, makes that happen before the next run
    starts instead of at garbage-collection time.
    """
    aclose = getattr(stream, "aclose", None)
    try:
        yield
    finally:
        if aclose is not None:
            await aclose()


def _extract_prompt_text(prompt: list[Any]) -> str:
    """Flatten ACP content blocks into a single text string."""
    parts: list[str] = []
    for block in prompt:
        text = getattr(block, "text", None)
        if isinstance(text, str) and text:
            parts.append(text)
            continue
        block_type = getattr(block, "type", None)
        if block_type == "resource":
            resource = getattr(block, "resource", None)
            value = getattr(resource, "text", None)
            if isinstance(value, str) and value:
                parts.append(value)
            else:
                uri = getattr(resource, "uri", None)
                if isinstance(uri, str) and uri:
                    parts.append(uri)
        elif block_type == "resource_link":
            uri = getattr(block, "uri", None)
            if isinstance(uri, str) and uri:
                parts.append(uri)
    return "\n".join(parts)


def _clean_cwd(cwd: str | None) -> str:
    """A blank working directory is absent, never a fabricated path."""
    return cwd.strip() if isinstance(cwd, str) else ""


def _extract_prompt_attachments(prompt: list[Any]) -> list[dict[str, str]]:
    """Collect image attachments from ACP prompt blocks (data-URL/base64)."""
    attachments: list[dict[str, str]] = []
    for block in prompt:
        mime_type = getattr(block, "mime_type", None)
        data = getattr(block, "data", None)
        if isinstance(mime_type, str) and isinstance(data, str) and mime_type.startswith("image/"):
            attachments.append({"mime_type": mime_type, "data": data})
    return attachments


# ---------------------------------------------------------------------------
# Tool-kind inference (Enhancement 4)
# ---------------------------------------------------------------------------

_READ_TOOLS = frozenset(
    {
        "read_file",
        "read",
        "cat",
        "grep",
        "glob",
        "ls",
        "list",
        "find",
        "search",
        "head",
        "tail",
    }
)
_EDIT_TOOLS = frozenset(
    {
        "write_file",
        "write",
        "edit_file",
        "edit",
        "create_file",
        "create",
        "delete_file",
        "delete",
        "remove",
        "move_file",
        "move",
        "rename",
        "mkdir",
        "rmdir",
    }
)
_EXECUTE_TOOLS = frozenset(
    {
        "run_command",
        "run",
        "execute",
        "exec",
        "bash",
        "shell",
        "terminal",
        "subprocess",
    }
)
_SEARCH_TOOLS = frozenset(
    {
        "web_search",
        "search_web",
        "fetch",
        "http_get",
        "http_post",
        "curl",
        "wget",
    }
)


def _infer_tool_kind(tool_name: str) -> str:
    """Map a tool name to an ACP ``ToolKind``.

    ACP supports ``read``, ``edit``, ``delete``, ``move``, ``search``,
    ``execute``, ``think``, ``fetch``, ``switch_mode``, ``other``.  We infer
    the kind from the tool name so ACP clients can distinguish read tools
    (e.g. ``read_file``, ``grep``) from edit tools (e.g. ``write_file``,
    ``edit_file``) and execute tools (e.g. ``run_command``).
    """
    name = tool_name.lower().strip()
    if name in _READ_TOOLS:
        return "read"
    if name in _EDIT_TOOLS:
        return "edit"
    if name in _EXECUTE_TOOLS:
        return "execute"
    if name in _SEARCH_TOOLS:
        return "fetch"
    return "other"


# ---------------------------------------------------------------------------
# Plan projection (Enhancement 5)
# ---------------------------------------------------------------------------


def _raw_to_plan_entries(raw: dict[str, Any] | None) -> list[Any] | None:
    """Convert a ``soothe.step.progress`` raw payload to ACP plan entries.

    Returns ``None`` when the raw payload is not a step-progress event.
    """
    if not raw:
        return None
    raw_type = str(raw.get("type") or "").strip()
    if raw_type != "soothe.step.progress":
        return None
    steps = raw.get("steps")
    todo = str(raw.get("todo") or "").strip()
    step = raw.get("step")
    done = raw.get("done")
    status = str(raw.get("status") or "").strip()
    if not steps or not isinstance(steps, int):
        return None
    entries: list[Any] = []
    for i in range(1, steps + 1):
        if i == step:
            entry_status = (
                status if status in ("pending", "in_progress", "completed") else "in_progress"
            )
            content = todo or f"Step {i}"
        elif done is not None and isinstance(done, int) and i <= done:
            entry_status = "completed"
            content = f"Step {i}"
        else:
            entry_status = "pending"
            content = f"Step {i}"
        entries.append(
            plan_entry(
                content=content,
                priority="medium",
                status=entry_status,  # type: ignore[arg-type]
            )
        )
    return entries if entries else None


# ---------------------------------------------------------------------------
# Tool content helpers (Enhancement 3)
# ---------------------------------------------------------------------------


def _tool_locations(args: dict[str, Any] | None) -> list[Any] | None:
    """Extract ACP ``ToolCallLocation`` entries from tool args."""
    if not args:
        return None
    from acp.schema import ToolCallLocation

    locations: list[Any] = []
    for key in ("file_path", "path", "target_file", "directory", "dir"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            locations.append(ToolCallLocation(path=value))
    return locations if locations else None


def _tool_raw_input(args: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return the tool args as ``raw_input`` for ACP tool calls."""
    if not args:
        return None
    return args


def _clarification_message_chunk(
    questions: tuple[dict[str, Any], ...],
    interrupt_ids: tuple[str, ...],
) -> Any:
    """Build the structured ``ask_user`` chunk for the ACP surface."""
    payload = build_clarification_payload(questions, interrupt_ids)
    primary_id = payload["interrupt_ids"][0] if payload["interrupt_ids"] else short_hex()
    return update_agent_message(
        resource_block(
            embedded_text_resource(
                uri=f"{CLARIFICATION_URI_PREFIX}{primary_id}",
                text=clarification_json_text(payload),
                mime_type="application/json",
            )
        )
    )


@dataclass(slots=True)
class _TurnContext:
    stop_reason: Literal["end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled"] = (
        "end_turn"
    )
    output_text: str = ""
    usage: UsageInfo | None = None
    denied: bool = False
    saw_output: bool = False
    tool_refresh_thoughts: set[str] | None = None


class FlowJetAcpAgent:
    """ACP ``Agent`` backed by a flowjet ``RuntimeBackend``."""

    def __init__(
        self,
        backend: RuntimeBackend,
        client: Client | None = None,
        registry: SessionRegistry | None = None,
        *,
        store: SessionStore | None = None,
        clarification_format: ClarificationFormat = "markdown",
        use_unstable_protocol: bool = True,
        approval_timeout: float = 300.0,
        session_page_size: int = 50,
    ) -> None:
        self._backend = backend
        self._client = client
        self._registry = registry or SessionRegistry()
        self._store = store
        self._clarification_format: ClarificationFormat = clarification_format
        self._use_unstable_protocol = use_unstable_protocol
        self._approval_timeout = approval_timeout
        self._session_page_size = max(1, session_page_size)
        self._client_capabilities: Any | None = None
        self._client_info: Any | None = None
        self._store_available = False

    # -- store / capabilities ------------------------------------------------

    async def _store_ready(self) -> bool:
        if self._store is None:
            return False
        ensure = getattr(self._store, "ensure_open", None)
        if callable(ensure):
            try:
                opened = await ensure()
            except Exception:  # noqa: BLE001
                logger.debug("session store could not be opened", exc_info=True)
                return False
            if not opened:
                return False
        return bool(getattr(self._store, "available", True))

    def _cap(self, name: str) -> Any:
        caps = self._client_capabilities
        return getattr(caps, name, None) if caps is not None else None

    def _degraded(self) -> RequestError:
        return RequestError.internal_error({"details": "session store unavailable"})

    async def _require_store(self) -> SessionStore:
        if self._store is None or not await self._store_ready():
            raise self._degraded()
        return self._store

    def _record(self, state: SessionState) -> SessionRecord:
        return SessionRecord(
            session_id=state.session_id,
            cwd=state.cwd,
            additional_directories=state.additional_directories,
            title=state.title,
            mode=state.mode,
            config_values=dict(state.config_values),
        )

    async def _persist(self, state: SessionState) -> None:
        upsert = getattr(self._store, "upsert_record", None)
        if callable(upsert):
            await upsert(self._record(state))

    async def _load_record(self, session_id: str) -> SessionRecord | None:
        getter = getattr(self._store, "get_record", None)
        if callable(getter):
            return await getter(session_id)
        return None

    def _mcp_guard(self, mcp_servers: list[Any] | None) -> None:
        if not mcp_servers:
            return
        names: list[str] = []
        for server in mcp_servers:
            name = getattr(server, "name", None) or getattr(server, "id", None)
            if name is None and isinstance(server, dict):
                name = server.get("name") or server.get("id")
            names.append(str(name) if name else "unnamed")
        raise RequestError.invalid_params(
            {"reason": "mcp_servers_unsupported", "unsupported": names}
        )

    def _modes(self, state: SessionState) -> Any:
        from acp.schema import SessionMode, SessionModeState

        return SessionModeState(
            current_mode_id=state.mode,
            available_modes=[
                SessionMode(id="agent", name="Agent", description="Autonomous execution"),
                SessionMode(id="ask", name="Ask", description="Ask before mutating tools"),
            ],
        )

    def _config_options(self, state: SessionState) -> list[Any]:
        from acp.schema import SessionConfigOptionSelect, SessionConfigSelectOption

        current = str(state.config_values.get(_CONFIG_ID, self._clarification_format))
        return [
            SessionConfigOptionSelect(
                id=_CONFIG_ID,
                name="Clarification format",
                description="How ask_user questions are delivered",
                category="model_config",
                current_value=current,
                options=[
                    SessionConfigSelectOption(value=value, name=value) for value in _CONFIG_VALUES
                ],
                type="select",
            )
        ]

    async def _emit(self, state: SessionState, update: Any) -> None:
        """Serialize session/update emission per session (RFC-006 §6.1)."""
        async with state.emit_lock:
            if self._client is not None:
                await self._client.session_update(state.session_id, update)

    async def _establish(self, state: SessionState) -> None:
        if state.established:
            return
        state.established = True
        await self._emit(state, update_available_commands([]))

    async def _derive_title(self, state: SessionState, text: str) -> None:
        if state.title is not None or not text.strip():
            return
        from acp.schema import SessionInfoUpdate

        title = " ".join(text.split())[:_TITLE_LIMIT]
        state.title = title
        await self._emit(
            state,
            SessionInfoUpdate(
                title=title,
                updated_at=datetime.now(UTC).isoformat(),
                session_update="session_info_update",
            ),
        )
        await self._persist(state)

    def _chunk(self, update: Any, state: SessionState) -> Any:
        update.message_id = state.message_id
        return update

    # -- ACP Agent protocol --------------------------------------------------

    def on_connect(self, conn: Client) -> None:
        """Called by the ACP SDK when the client connection is ready."""
        self._client = conn

    async def initialize(
        self,
        protocol_version: int,
        client_capabilities: Any | None = None,
        client_info: Any | None = None,
        **kwargs: Any,
    ) -> Any:
        from acp.schema import (
            AgentCapabilities,
            Implementation,
            InitializeResponse,
            McpCapabilities,
            PromptCapabilities,
            SessionAdditionalDirectoriesCapabilities,
            SessionCapabilities,
            SessionCloseCapabilities,
            SessionForkCapabilities,
            SessionListCapabilities,
            SessionResumeCapabilities,
        )

        self._client_capabilities = client_capabilities
        self._client_info = client_info
        self._store_available = await self._store_ready()
        version = protocol_version if protocol_version <= PROTOCOL_VERSION else PROTOCOL_VERSION
        session_caps = SessionCapabilities()
        if self._store_available:
            session_caps = SessionCapabilities(
                list=SessionListCapabilities(),
                additional_directories=SessionAdditionalDirectoriesCapabilities(),
                fork=SessionForkCapabilities() if self._use_unstable_protocol else None,
                resume=SessionResumeCapabilities() if self._use_unstable_protocol else None,
                close=SessionCloseCapabilities() if self._use_unstable_protocol else None,
            )
        return InitializeResponse(
            protocol_version=version,
            agent_capabilities=AgentCapabilities(
                load_session=self._store_available,
                prompt_capabilities=PromptCapabilities(
                    image=True, embedded_context=True, audio=False
                ),
                mcp_capabilities=McpCapabilities(http=False, sse=False, acp=False),
                session_capabilities=session_caps,
            ),
            agent_info=Implementation(
                name="flowjet-server",
                title="FlowJet Server",
                version=flowjet_version,
            ),
        )

    async def new_session(
        self,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        from acp.schema import NewSessionResponse

        self._mcp_guard(mcp_servers)
        session_id = new_acp_id()
        state = self._registry.create(
            session_id,
            cwd=_clean_cwd(cwd),
            additional_directories=tuple(additional_directories or ()),
            config_values={_CONFIG_ID: self._clarification_format},
        )
        await self._persist(state)
        await self._establish(state)
        return NewSessionResponse(
            session_id=session_id,
            modes=self._modes(state),
            config_options=self._config_options(state),
        )

    async def load_session(
        self,
        cwd: str,
        session_id: str,
        mcp_servers: list[Any] | None = None,
        additional_directories: list[str] | None = None,
        **kwargs: Any,
    ) -> Any:
        from acp.schema import LoadSessionResponse

        self._mcp_guard(mcp_servers)
        store = await self._require_store()
        record = await self._load_record(session_id)
        if record is None:
            raise RequestError.resource_not_found(uri=session_id)
        state = self._registry.get(session_id)
        if state is None:
            state = self._registry.create(
                session_id,
                cwd=record.cwd or cwd,
                additional_directories=record.additional_directories,
                mode=record.mode or "agent",
                config_values=dict(record.config_values),
                title=record.title,
            )
        else:
            # The persisted workspace wins over a blank client cwd.
            state.cwd = record.cwd or _clean_cwd(cwd)
        await self._establish(state)
        replay_ids = _ReplayIds()
        for entry in await store.read_history(session_id):
            update = self._history_update(entry, state, replay_ids)
            if update is not None:
                await self._emit(state, update)
        return LoadSessionResponse(
            modes=self._modes(state), config_options=self._config_options(state)
        )

    def _history_update(
        self, entry: HistoryEntry, state: SessionState, replay_ids: _ReplayIds
    ) -> Any:
        """Project one persisted entry; emit only what the record carries."""
        if entry.kind == "user" and entry.text:
            return self._chunk(update_user_message(text_block(entry.text)), state)
        if entry.kind == "agent" and entry.text:
            return self._chunk(update_agent_message_text(entry.text), state)
        if entry.kind == "thought" and entry.text:
            return self._chunk(update_agent_thought_text(entry.text), state)
        if entry.kind == "tool_call":
            return start_tool_call(
                tool_call_id=entry.tool_call_id or replay_ids.for_call(),
                title=entry.title or "tool",
                raw_input=entry.raw_input,
            )
        if entry.kind == "tool_result":
            # A result without its own id follows the calls in order, so pair
            # it with the next synthetic id instead of minting an unrelated one.
            call_id = entry.tool_call_id or replay_ids.for_result()
            content = None
            if entry.raw_output is None and entry.text:
                content = [tool_content(text_block(entry.text))]
            status = entry.status if entry.status in _TOOL_STATUSES else None
            return update_tool_call(
                tool_call_id=call_id,
                status=cast("Literal['pending', 'in_progress', 'completed', 'failed']", status),
                content=content,
                raw_output=entry.raw_output,
            )
        return None

    async def list_sessions(
        self, cwd: str | None = None, cursor: str | None = None, **kwargs: Any
    ) -> Any:
        from acp.schema import ListSessionsResponse, SessionInfo

        store = await self._require_store()
        try:
            page = await store.list_sessions(cwd=cwd, cursor=cursor, limit=self._session_page_size)
        except SessionStoreDegradedError as exc:
            # The ordering behind this cursor is gone (the checkpointer dropped
            # out mid-pagination); say so instead of switching cursor algebras.
            raise RequestError.internal_error(
                {"details": str(exc), "hint": "restart listing without a cursor"}
            ) from exc
        sessions = [
            SessionInfo(
                session_id=record.session_id,
                cwd=record.cwd,
                additional_directories=list(record.additional_directories) or None,
                title=record.title,
                updated_at=record.updated_at,
            )
            for record in page.sessions
        ]
        return ListSessionsResponse(sessions=sessions, next_cursor=page.next_cursor)

    async def set_session_mode(self, session_id: str, mode_id: str, **kwargs: Any) -> Any:
        from acp.schema import SetSessionModeResponse

        state = self._registry.require(session_id)
        if mode_id not in _MODES:
            raise RequestError.invalid_params({"reason": "unknown_mode", "modeId": mode_id})
        if state.mode_pinned and mode_id != state.mode:
            raise RequestError.invalid_params({"reason": "interaction_mode_conflict"})
        if mode_id != state.mode:
            state.mode = mode_id
            await self._emit(state, update_current_mode(mode_id))
            await self._persist(state)
        return SetSessionModeResponse()

    async def set_config_option(
        self, config_id: str, session_id: str, value: str | bool, **kwargs: Any
    ) -> Any:
        from acp.schema import ConfigOptionUpdate, SetSessionConfigOptionResponse

        state = self._registry.require(session_id)
        if config_id != _CONFIG_ID or not isinstance(value, str) or value not in _CONFIG_VALUES:
            raise RequestError.invalid_params(
                {"reason": "unknown_config_option", "configId": config_id}
            )
        state.config_values[_CONFIG_ID] = value
        options = self._config_options(state)
        await self._emit(
            state,
            ConfigOptionUpdate(config_options=options, session_update="config_option_update"),
        )
        await self._persist(state)
        return SetSessionConfigOptionResponse(config_options=options)

    async def authenticate(self, method_id: str, **kwargs: Any) -> Any:
        raise RequestError.auth_required()

    # -- turn projection -----------------------------------------------------

    def _validate_prompt_blocks(self, prompt: list[Any]) -> None:
        for block in prompt:
            if getattr(block, "type", None) == "audio":
                raise RequestError.invalid_params({"reason": "audio_not_supported"})

    async def _emit_user_blocks(self, state: SessionState, prompt: list[Any]) -> None:
        for block in prompt:
            try:
                await self._emit(state, self._chunk(update_user_message(block), state))
            except Exception:  # noqa: BLE001
                text = getattr(block, "text", None)
                if isinstance(text, str) and text:
                    await self._emit(
                        state, self._chunk(update_user_message(text_block(text)), state)
                    )

    async def prompt(
        self,
        session_id: str,
        prompt: list[Any],
        **kwargs: Any,
    ) -> Any:
        from acp.schema import PromptResponse, Usage

        state = self._registry.require(session_id)
        if state.in_flight:
            raise RequestError.invalid_request({"reason": "turn_in_flight"})
        self._validate_prompt_blocks(prompt)
        state.in_flight = True
        state.mode_pinned = True
        state.message_id = new_message_id()
        input_text = _extract_prompt_text(prompt)
        models = await self._backend.list_models()
        model = models[0].id if models else "default"
        metadata: dict[str, Any] = {"source": "acp"}
        if state.cwd:
            metadata["workspace"] = state.cwd
        metadata["interaction_mode"] = state.mode
        if kwargs.get("emit_tools"):
            metadata["emit_tools"] = True
        request = RunRequest(
            model=model,
            input_text=input_text,
            session=session_id,
            run_id=new_acp_id(),
            metadata=metadata,
            attachments=tuple(_extract_prompt_attachments(prompt)) or None,
        )
        state.run_id = request.run_id
        ctx = _TurnContext(tool_refresh_thoughts=set())
        await self._emit_user_blocks(state, prompt)
        await self._derive_title(state, input_text)

        task = asyncio.ensure_future(self._drive(state, request, ctx))
        state.task = task
        try:
            await task
        except asyncio.CancelledError:
            ctx.stop_reason = "cancelled"
        finally:
            state.task = None
            state.run_id = None
            state.in_flight = False

        usage = None
        if ctx.usage is not None:
            usage = Usage(
                total_tokens=ctx.usage.total_tokens,
                input_tokens=ctx.usage.input_tokens,
                output_tokens=ctx.usage.output_tokens,
                cached_read_tokens=ctx.usage.cache_read_tokens,
                cached_write_tokens=ctx.usage.cache_creation_tokens,
            )
        return PromptResponse(stop_reason=ctx.stop_reason, usage=usage)

    async def _drive(self, state: SessionState, request: RunRequest, ctx: _TurnContext) -> None:
        """Project runtime events, resuming an approval escalation in-turn."""
        current = request
        while True:
            pending: InterruptWaiting | None = None
            # Own the stream's lifetime: closing it here runs the backend's
            # workspace commit and gate release before the resume run starts,
            # instead of leaving them to async-generator finalization.
            stream = self._backend.stream_run(current)
            async with _closing(stream):
                async for event in stream:
                    if isinstance(event, RunStarted):
                        await self._emit(
                            state,
                            self._chunk(
                                update_agent_thought_text(
                                    f"Run {event.run_id} started on {event.model}"
                                ),
                                state,
                            ),
                        )
                    elif isinstance(event, Progress):
                        await self._project_progress(state, event, ctx)
                    elif isinstance(event, Narration):
                        if event.text:
                            await self._emit(
                                state, self._chunk(update_agent_thought_text(event.text), state)
                            )
                    elif isinstance(event, ToolStarted):
                        await self._emit(
                            state,
                            start_tool_call(
                                tool_call_id=event.call_id or event.tool,
                                title=event.tool,
                                kind=_infer_tool_kind(event.tool),  # type: ignore[arg-type]
                                status="in_progress",
                                locations=_tool_locations(event.args),
                                raw_input=_tool_raw_input(event.args),
                            ),
                        )
                    elif isinstance(event, ToolCompleted):
                        raw_output = None
                        if event.detail:
                            raw_output = {"detail": event.detail, "preview": event.preview}
                        elif event.preview:
                            raw_output = {"preview": event.preview}
                        await self._emit(
                            state,
                            update_tool_call(
                                tool_call_id=event.call_id or event.tool,
                                status="completed" if event.ok else "failed",
                                raw_output=raw_output,
                            ),
                        )
                    elif isinstance(event, OutputTextDelta):
                        await self._emit(
                            state, self._chunk(update_agent_message_text(event.delta), state)
                        )
                        ctx.output_text += event.delta
                        ctx.saw_output = True
                    elif isinstance(event, InterruptWaiting):
                        if event.questions:
                            await self._project_clarification(state, event, ctx)
                        elif event.interrupt_ids or event.action_requests:
                            pending = event
                            break
                    elif isinstance(event, RunCompleted):
                        final = event.output_text or ""
                        if final and not ctx.saw_output:
                            await self._emit(
                                state, self._chunk(update_agent_message_text(final), state)
                            )
                            ctx.saw_output = True
                        ctx.output_text = final or ctx.output_text
                        ctx.usage = event.usage
                        ctx.stop_reason = "end_turn"
                    elif isinstance(event, RunFailed):
                        if event.code == "cancelled":
                            ctx.stop_reason = "cancelled"
                        else:
                            ctx.stop_reason = "end_turn"
                        label = (
                            f"{event.exc_type}: {event.message}"
                            if event.exc_type
                            else event.message
                        )
                        if event.traceback:
                            logger.error(
                                "run failed (session=%s):\n%s", state.session_id, event.traceback
                            )
                        await self._emit(
                            state, self._chunk(update_agent_message_text(f"Error: {label}"), state)
                        )
            if pending is None:
                break
            decision, denied = await self._resolve_approval(state, pending)
            ctx.denied = denied
            current = replace(current, run_id=new_acp_id(), resume_value=decision)
            state.run_id = current.run_id
        if ctx.denied and not ctx.saw_output:
            ctx.stop_reason = "refusal"

    async def _project_progress(
        self, state: SessionState, event: Progress, ctx: _TurnContext
    ) -> None:
        plan_entries = _raw_to_plan_entries(event.raw)
        if plan_entries is not None:
            await self._emit(state, update_plan(plan_entries))
        raw = event.raw if isinstance(event.raw, dict) else None
        tool_refresh = raw is not None and raw.get("type") == "soothe.tool.started"
        if tool_refresh and raw is not None:
            args = raw.get("args") if isinstance(raw.get("args"), dict) else None
            call_id = str(raw.get("tool_call_id") or "").strip()
            tool_name = str(raw.get("tool") or "").strip()
            if call_id or tool_name:
                await self._emit(
                    state,
                    update_tool_call(
                        tool_call_id=call_id or tool_name,
                        status="in_progress",
                        locations=_tool_locations(args),
                        raw_input=_tool_raw_input(args),
                    ),
                )
        thought_key = (
            str((raw or {}).get("tool_call_id") or (raw or {}).get("tool") or "")
            if tool_refresh
            else None
        )
        refreshes = ctx.tool_refresh_thoughts or set()
        if thought_key is not None and thought_key in refreshes:
            return
        if thought_key is not None:
            refreshes.add(thought_key)
            ctx.tool_refresh_thoughts = refreshes
        thought = self._chunk(update_agent_thought(text_block(event.message)), state)
        if event.raw:
            thought.field_meta = event.raw
        await self._emit(state, thought)

    async def _project_clarification(
        self, state: SessionState, event: InterruptWaiting, ctx: _TurnContext
    ) -> None:
        ctx.stop_reason = "end_turn"
        await self._emit(
            state,
            self._chunk(update_agent_thought_text(event.message or "Waiting for input"), state),
        )
        fmt = str(state.config_values.get(_CONFIG_ID, self._clarification_format))
        if fmt in ("markdown", "both"):
            block = render_clarification_markdown(event.questions)
            await self._emit(state, self._chunk(update_agent_message_text(block), state))
            ctx.output_text += block
            ctx.saw_output = True
        if fmt in ("json", "both"):
            await self._emit(
                state,
                self._chunk(
                    _clarification_message_chunk(event.questions, event.interrupt_ids), state
                ),
            )
        await self._maybe_elicitation(state, event)

    async def _maybe_elicitation(self, state: SessionState, event: InterruptWaiting) -> None:
        # Only call the form channel when the client advertised that specific
        # sub-capability (RFC-006 §5.3: never call an unadvertised method).
        elicitation = self._cap("elicitation")
        if self._client is None or getattr(elicitation, "form", None) is None:
            return
        from acp.schema import ElicitationFormSessionMode, ElicitationSchema

        try:
            coro = self._client.create_elicitation(
                event.message or "Please answer the following questions",
                ElicitationFormSessionMode(
                    session_id=state.session_id,
                    requested_schema=ElicitationSchema(type="object"),
                ),
            )
            if self._approval_timeout > 0:
                await asyncio.wait_for(coro, self._approval_timeout)
            else:
                await coro
        except Exception:  # noqa: BLE001
            logger.warning(
                "session %s: elicitation unavailable; using baseline clarification",
                state.session_id,
                exc_info=True,
            )

    # -- approval escalation -------------------------------------------------

    @staticmethod
    def _group_requests(
        requests: list[dict[str, Any]], ids: list[str]
    ) -> list[tuple[str, list[int]]]:
        """Map each interrupt id to the positions of the requests it carries.

        Requests record the interrupt they were suspended under; when none do
        and the counts line up, positions pair by order. Anything else is an
        unknown pairing, and the caller falls back to giving every interrupt
        the full decision list.
        """
        every = list(range(len(requests)))
        if len(ids) <= 1:
            return [(ids[0] if ids else "", every)]
        tagged: dict[str, list[int]] = {}
        for position, request in enumerate(requests):
            interrupt_id = str(request.get("interrupt_id") or "")
            if interrupt_id not in ids:
                if len(ids) == len(requests):
                    return [(iid, [index]) for index, iid in enumerate(ids)]
                return [(iid, every) for iid in ids]
            tagged.setdefault(interrupt_id, []).append(position)
        return list(tagged.items())

    async def _ask_permission(self, state: SessionState, detail: dict[str, Any]) -> bool:
        """Render one pending tool call and resolve it; never fail open."""
        from acp.schema import PermissionOption, ToolCallUpdate

        tool_name = str(
            detail.get("tool") or detail.get("name") or detail.get("action_name") or "tool"
        )
        args = detail.get("args") if isinstance(detail.get("args"), dict) else None
        call_id = str(detail.get("tool_call_id") or detail.get("id") or short_hex())
        await self._emit(
            state,
            start_tool_call(
                tool_call_id=call_id,
                title=tool_name,
                kind=_infer_tool_kind(tool_name),  # type: ignore[arg-type]
                status="pending",
                locations=_tool_locations(args),
                raw_input=_tool_raw_input(args),
            ),
        )
        approved = False
        selected: str | None = None
        policy = state.tool_policy.get(tool_name)
        if policy is not None:
            # An earlier session-scoped answer decides without asking again.
            approved = policy == "allow"
        elif self._client is not None:
            options = [
                PermissionOption(option_id="approve", name="Allow once", kind="allow_once"),
                PermissionOption(
                    option_id="approve_for_session", name="Allow for session", kind="allow_always"
                ),
                PermissionOption(option_id="reject", name="Reject", kind="reject_once"),
                PermissionOption(
                    option_id="reject_always", name="Reject always", kind="reject_always"
                ),
            ]
            try:
                coro = self._client.request_permission(
                    state.session_id,
                    tool_call=ToolCallUpdate(
                        tool_call_id=call_id,
                        title=tool_name,
                        status="pending",
                        raw_input=_tool_raw_input(args),
                    ),
                    options=options,
                )
                if self._approval_timeout > 0:
                    response = await asyncio.wait_for(coro, self._approval_timeout)
                else:
                    response = await coro
                outcome = getattr(response, "outcome", None)
                selected = getattr(outcome, "option_id", None) if outcome is not None else None
                approved = getattr(outcome, "outcome", None) == "selected" and selected in (
                    "approve",
                    "approve_for_session",
                )
            except Exception:  # noqa: BLE001 - any failure is a denial
                logger.warning(
                    "session %s: permission request for %s failed; denying",
                    state.session_id,
                    tool_name,
                    exc_info=True,
                )
        if selected == "approve_for_session":
            state.tool_policy[tool_name] = "allow"
        elif selected == "reject_always":
            state.tool_policy[tool_name] = "deny"
        await self._emit(
            state,
            update_tool_call(tool_call_id=call_id, status="completed" if approved else "failed"),
        )
        return approved

    async def _resolve_approval(
        self, state: SessionState, event: InterruptWaiting
    ) -> tuple[dict[str, Any], bool]:
        """Resolve every gated action request, then build the resume payload.

        Each action request is shown and decided exactly once. The payload
        gives every interrupt at least as many decisions as it carries
        requests: the host pads a short list with ``approve``, so an unknown
        pairing duplicates the full list rather than guessing a shorter one.
        """
        requests = list(event.action_requests) or [{}]
        ids = [str(i) for i in event.interrupt_ids if str(i)]
        approved = [await self._ask_permission(state, detail) for detail in requests]
        decisions = [{"type": "approve" if ok else "reject"} for ok in approved]
        denied = not all(approved)
        if not ids or (len(ids) == 1 and not _INTERRUPT_ID.fullmatch(ids[0])):
            # Nothing to key by, or a single id langgraph would not route.
            return {"decisions": decisions}, denied
        groups = dict(self._group_requests(requests, ids))
        resume = {
            iid: {"decisions": [decisions[p] for p in groups.get(iid, range(len(decisions)))]}
            for iid in ids
        }
        return resume, denied

    # -- session lifecycle ---------------------------------------------------

    async def fork_session(
        self,
        session_id: str,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        from acp.schema import ForkSessionResponse

        self._mcp_guard(mcp_servers)
        store = await self._require_store()
        source = self._registry.get(session_id) or await self._load_record(session_id)
        if source is None:
            raise RequestError.resource_not_found(uri=session_id)
        new_id = new_acp_id()
        await store.copy_session(session_id, new_id)
        state = self._registry.create(
            new_id,
            cwd=_clean_cwd(cwd),
            additional_directories=tuple(additional_directories or ()),
            config_values={_CONFIG_ID: self._clarification_format},
        )
        await self._persist(state)
        await self._establish(state)
        return ForkSessionResponse(
            session_id=new_id, modes=self._modes(state), config_options=self._config_options(state)
        )

    async def resume_session(
        self,
        session_id: str,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        from acp.schema import ResumeSessionResponse

        self._mcp_guard(mcp_servers)
        await self._require_store()
        record = await self._load_record(session_id)
        state = self._registry.get(session_id)
        if state is None:
            if record is None:
                raise RequestError.resource_not_found(uri=session_id)
            state = self._registry.create(
                session_id,
                cwd=record.cwd or cwd,
                additional_directories=record.additional_directories,
                mode=record.mode or "agent",
                config_values=dict(record.config_values),
                title=record.title,
            )
        # Attach in the client's cwd when it names one; a blank cwd must not
        # erase the recorded workspace (and must not be persisted over it).
        cleaned_cwd = _clean_cwd(cwd)
        if cleaned_cwd:
            state.cwd = cleaned_cwd
        await self._persist(state)
        await self._establish(state)
        return ResumeSessionResponse(
            modes=self._modes(state), config_options=self._config_options(state)
        )

    async def close_session(self, session_id: str, **kwargs: Any) -> Any:
        from acp.schema import CloseSessionResponse

        state = self._registry.require(session_id)
        run_id = state.run_id
        task = state.task
        if task is not None and not task.done():
            task.cancel()
        if run_id:
            try:
                await self._backend.delete_run(run_id)
            except Exception:  # noqa: BLE001
                logger.debug("close: backend delete_run failed", exc_info=True)
        await self._registry.release(session_id)
        return CloseSessionResponse()

    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        state = self._registry.get(session_id)
        if state is None:
            return
        task = state.task
        if task is not None and not task.done():
            task.cancel()
        run_id = state.run_id
        state.run_id = None
        if run_id:
            try:
                await self._backend.delete_run(run_id)
            except Exception:  # noqa: BLE001
                logger.debug("cancel: backend delete_run failed", exc_info=True)

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method.startswith(_EXTENSION_NAMESPACE):
            return {"version": flowjet_version}
        raise RequestError.method_not_found(f"_{method}")

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        pass


def build_acp_agent_factory(
    backend: RuntimeBackend,
    *,
    clarification_format: ClarificationFormat = "markdown",
    store: SessionStore | None = None,
    use_unstable_protocol: bool = True,
    approval_timeout: float = 300.0,
    session_page_size: int = 50,
):
    """Return an ``AgentFactory``: ``Client → FlowJetAcpAgent``."""

    def factory(client: Client) -> FlowJetAcpAgent:
        return FlowJetAcpAgent(
            backend=backend,
            client=client,
            registry=SessionRegistry(),
            clarification_format=clarification_format,
            store=store,
            use_unstable_protocol=use_unstable_protocol,
            approval_timeout=approval_timeout,
            session_page_size=session_page_size,
        )

    return factory
