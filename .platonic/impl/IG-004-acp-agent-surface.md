# ACP Agent Surface Implementation Architecture

> Implementation guide for complete ACP support in flowjet-server.
>
> **Crate/Module**: `flowjet.server.acp` (+ `flowjet.core.sessions`, `flowjet.core.runtime.isolation.session_store`)
> **Source**: Derived from [RFC-006](../specs/RFC-006-acp-agent-surface.md)
> **Related RFCs**: RFC-001, RFC-002, RFC-003
> **Language**: Python 3.12
> **Framework**: FastAPI / Starlette, `agent-client-protocol[http]>=0.12.1,<1.0.0`

---

## 1. Overview

### 1.1 Purpose

This document specifies the **implementation architecture** for the complete
ACP surface defined in RFC-006. It closes all 13 contract gaps (C-01…C-13) and
5 completeness gaps (S-01…S-05) of RFC-006 Appendix A by introducing a
session registry, a persisted session store, an owned connection construction
seam, capability-shaped advertisement, an approval coordinator, and the full
turn projection.

### 1.2 Scope

**In Scope**:
- `SessionStore` protocol, `SessionRecord`/`SessionPage`/`HistoryEntry` types,
  a portable checkpointer-backed store, and a flowjet-owned session index.
- `ConnectionState`/`ConnectionRegistry`/`AcpServer` subclasses enabling the
  unstable protocol behind an operator setting; bearer auth on `/acp`.
- `SessionRegistry` (per-connection state) and the rewritten
  `FlowJetAcpAgent`: all 12 routed methods, honest errors, capability-gated
  client callbacks plus the core `session/request_permission` path, approval
  escalation, and 10 of the 13 `session/update` variants.
- Configuration for unstable protocol, approval timeout, session page size,
  and session-index path.
- Unit + integration tests for every guide section.

**Out of Scope** (per RFC-006 §2.2 and §7.1):
- The 17 SDK-declared-but-unrouted method strings; they stay `-32601`.
- Streamable HTTP (POST + SSE) route registration; RFC-006 §10 leaves it open.
  The owned connection seam nevertheless covers that SDK path.
- MCP client support, host approval policy, client fs/terminal as tool path.
  No `fs/*` or `terminal/*` wrappers are implemented; §7.4's capability gates
  apply only if operator opt-in wrappers are added later.
- `usage_update`, `plan_update`, `plan_removed`: no context-window size or
  plan-document data source exists, so §7.1's data-source rule omits them.
- SDK 1.x upgrade (RFC-006 §A.5); the pin stays `<1.0.0`.

### 1.3 Spec Compliance

This guide **refines** RFC-006 with the concrete details delegated by §2.2
and **MUST NOT contradict** it. Appendix A maps each RFC requirement to a
guide section.

---

## 2. Architectural Position

### 2.1 System Context

```
ACP client (editor / SDK)
   │ JSON-RPC over WebSocket, Bearer auth at upgrade
   ▼
FastAPI /acp route ── auth ──► handle_asgi_websocket (SDK)
                                   │ create_websocket_connection()
                                   ▼
                     FlowJetAcpServer (owned construction,
                     use_unstable_protocol flag)
                                   │ agent factory
                                   ▼
                     FlowJetAcpAgent ── SessionRegistry (per connection)
                       │  │  │
        session/update │  │  └─ ApprovalCoordinator → request_permission
                       │  └──── SessionStore (optional backend capability)
                       └─────── RuntimeBackend.stream_run / delete_run
                                       │
                       Checkpointer + SessionIndex (persisted state)
```

### 2.2 Dependency Graph

```
server/http/app.py ─► server/acp/connection.py ─► acp.http.server (public classes)
        │            └► server/acp/routes.py ─► acp.ws.server
        └► server/acp/agent.py ─► server/acp/session.py ─► core/sessions.py
                              ─► core/protocol.py / core/events.py
                              ─► acp.helpers / acp.schema / acp.exceptions
core/bridges/base.py ─► core/runtime/isolation/session_store.py ─► core/sessions.py
                                          └► core/agent/workspace.py (Checkpointers)
```

### 2.3 Module Responsibilities

| Module | Responsibility | Dependencies |
|--------|----------------|--------------|
| `core/sessions.py` | Data types + `SessionStore` protocol + `SessionIndex` + `InMemorySessionStore` | stdlib only |
| `core/runtime/isolation/session_store.py` | `CheckpointSessionStore`: portable checkpointer reads, paging, replay, copy | `core.sessions`, `core.agent.workspace` |
| `server/acp/connection.py` | `FlowJetConnectionState`, `FlowJetRegistry`, `FlowJetAcpServer` | `acp.http.server` public classes |
| `server/acp/session.py` | `SessionState`, `SessionRegistry` per-connection state and per-session locks | `asyncio`, `core.sessions` |
| `server/acp/agent.py` | Full ACP Agent implementation, projection, approval, errors | all of the above + `acp.*` |
| `server/acp/routes.py` | Bearer check before `initialize`, then delegate to SDK WS handler | `server.http.auth` |
| `core/events.py`, `core/bridges/nano/mapping.py` | Carry approval escalation details on `InterruptWaiting` | existing event pipeline |

### 2.4 Dependency Constraints

`flowjet.server.acp`:
- **MUST** use only `acp.http.server`'s public `ConnectionState`,
  `ConnectionRegistry`, `AcpServer` classes and `acp.agent.connection.AgentSideConnection`;
  **MUST NOT** depend on `MessageRouter`/`build_agent_router` internals.
- **MUST NOT** import worker-owned checkpointer handles.
- **MAY** use `acp.helpers` (present in the pinned 0.12.1).

---

## 3. Module Structure

```
src/flowjet/
├── core/
│   ├── sessions.py                    # NEW: types, protocol, SessionIndex, InMemorySessionStore
│   ├── events.py                      # MODIFY: InterruptWaiting.action_requests
│   ├── bridges/nano/mapping.py        # MODIFY: propagate escalation details
│   ├── bridges/base.py                # MODIFY: attach store in IsolatingBackendBuilder.build
│   └── runtime/isolation/
│       ├── session_store.py           # NEW: CheckpointSessionStore
│       ├── backend.py                 # MODIFY: optional session_store attribute
│       └── __init__.py                # MODIFY: export
├── server/
│   ├── config.py                      # MODIFY: 4 new settings
│   ├── http/
│   │   ├── app.py                     # MODIFY: owned server, injected store, auth wiring
│   │   └── auth.py                    # MODIFY: shared verify_bearer helper
│   └── acp/
│       ├── connection.py              # NEW: FlowJetAcpServer seam
│       ├── session.py                 # NEW: registry
│       ├── agent.py                   # REWRITE
│       ├── routes.py                  # MODIFY: bearer auth
│       └── __init__.py                # MODIFY: exports
tests/unit/server/                     # NEW test files (see §9)
tests/integration/acp/test_acp_websocket.py  # MODIFY fixture + new cases
examples/e2e_acp_websocket.py          # MODIFY unstable assertions
```

---

## 4. Core Types

### 4.1 `core/sessions.py` — shared types

```python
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
    async def list_sessions(self, *, cwd: str | None, cursor: str | None,
                            limit: int) -> SessionPage: ...
    async def read_history(self, session_id: str) -> list[HistoryEntry]: ...
    async def copy_session(self, source_id: str, target_id: str) -> None: ...
```

`SessionIndex` is a JSON file (`<home>/data/sessions.json`) holding
`SessionRecord` objects, protected by an `asyncio.Lock`, with `get`, `upsert`,
`list`, `close`. It is the **single source of truth** for session metadata
(cwd, additional directories, title, mode, config values) per RFC-006 §6.2's
sanctioned fallback; `RunRequest.metadata` does not reach checkpoint metadata.
`updated_at` is ISO-8601 UTC. `cursor` for index-only paging is the last
`session_id` (opaque string).

`InMemorySessionStore` implements the protocol with a dict of records plus
history; it is an injectable test/development double, explicitly not a default.

### 4.2 `core/runtime/isolation/session_store.py`

```python
class CheckpointSessionStore:
    def __init__(self, *, index: SessionIndex, config_path: str | Path | None,
                 policy: str | None) -> None: ...
    async def ensure_open(self) -> bool: ...   # lazy, main-loop-only handle
    async def close(self) -> None: ...
    @property available(self) -> bool: ...
    async def list_sessions(...)-> SessionPage: ...
    async def read_history(session_id)-> list[HistoryEntry]: ...
    async def copy_session(source_id, target_id)-> None: ...
    async def upsert_record(record: SessionRecord)-> None: ...
    async def get_record(session_id)-> SessionRecord | None: ...
```

`ensure_open()` opens `Checkpointers.open(config)` on the calling loop with
`FlowJetConfigLoader.load(config_path, backend=resolve_backend(Surface.SERVER))` and
`checkpointer_policy_enabled(policy)` guarding it; `None` saver → degraded.
Only `alist`, `aget_tuple`, `aput`, `acopy_thread` are used — never store SQL.
`list_sessions` pages checkpoints (`checkpoint_id DESC`, `before` = cursor),
dedupes by thread, derives `updated_at` from `checkpoint["ts"]`, uses
`filter={"workspace": cwd}` when a cwd is given, and joins `SessionIndex`.
`read_history` walks `checkpoint["channel_values"]["messages"]` plus the head
tuple's `pending_writes` message channel tolerantly (dicts, objects, serialized
payloads), deduplicates them, and never fabricates missing content.
`copy_session` tries `acopy_thread` and falls back to a portable head-checkpoint
`aput` because both installed savers leave `acopy_thread` unimplemented; it
also copies the index record with the target id and cwd.

### 4.3 `server/acp/session.py`

```python
@dataclass(slots=True)
class SessionState:
    session_id: str
    cwd: str
    additional_directories: tuple[str, ...]
    mode: str
    config_values: dict[str, str | bool]
    title: str | None
    emit_lock: asyncio.Lock
    run_id: str | None = None
    task: asyncio.Task[Any] | None = None
    in_flight: bool = False
    message_id: str | None = None

class SessionRegistry:
    def create(...) -> SessionState: ...
    def require(session_id: str) -> SessionState: ...  # raises RequestError.resource_not_found
    def get(session_id: str) -> SessionState | None: ...
    def established(self) -> bool: ...
    async def release(session_id: str) -> None: ...   # cancel task, clear state
```

RFC-006 §6.1: one registry per connection (agent instance), serialized
`session/update` emission per session via `emit_lock`, and a second
`session/prompt` on an in-flight turn rejected rather than interleaved.

---

## 5. Key Interfaces

### 5.1 `server/acp/connection.py`

```python
class FlowJetConnectionState(ConnectionState):
    def __init__(self, connection_id, agent_factory, *, multiplex=False,
                 use_unstable_protocol=True): ...
class FlowJetRegistry(ConnectionRegistry):
    def __init__(self, *, use_unstable_protocol=True): ...
    def create(self, agent_factory) -> ConnectionState: ...
    def create_multiplex(self, agent_factory) -> ConnectionState: ...
class FlowJetAcpServer(AcpServer):
    def __init__(self, agent_factory, *, use_unstable_protocol=True): ...
```

`FlowJetConnectionState.__init__` mirrors the SDK's 19-line state setup but
constructs `AgentSideConnection(agent_factory, server_side, listening=True,
use_unstable_protocol=flag)` (imported from `acp.agent.connection`).
`create`/`create_multiplex` mirror `uuid.uuid4().hex` + `state.start()` +
registry insert. WS handler and `AcpServer` POST paths are unchanged.

### 5.2 `FlowJetAcpAgent`

```python
class FlowJetAcpAgent:
    def __init__(self, *, backend, client=None, registry: SessionRegistry,
                 store: SessionStore | None = None,
                 clarification_format="markdown",
                 use_unstable_protocol=True,
                 approval_timeout=300.0,
                 session_page_size=50): ...
    def on_connect(self, conn) -> None: ...
    # 12 routed handlers + ext_method/ext_notification, all with **kwargs
```

`build_acp_agent_factory(backend, *, clarification_format, store, flag,
approval_timeout, session_page_size)` creates a fresh registry per connection.

| Handler | Obligation |
|---|---|
| `initialize` | retain `client_capabilities`/`client_info`; advertise per §5.3 |
| `new_session` | validate MCP, create registry state + index record, modes/config, `available_commands_update` |
| `load_session` | `require` via store, replay history before returning, modes/config, `available_commands_update` |
| `list_sessions` | store paging → `SessionInfo` with cwd/title/updatedAt/additionalDirectories + `nextCursor` |
| `prompt` | one turn, `user_message_chunk` echo, projection, approval loop, `stop_reason` + usage |
| `cancel` | cancel local task **and** `delete_run(run_id)`; `asyncio.CancelledError` and `RunFailed(code="cancelled")` set `stop_reason="cancelled"` (RFC-006 §5.2, §7.2) |
| `set_session_mode` | apply allowed mode, `current_mode_update`, persist; else `invalid_params` |
| `set_config_option` | apply known option, full option list, `config_option_update`, persist |
| `authenticate` | `RequestError.auth_required` |
| `fork_session` | `store.copy_session`, record new cwd, modes/config |
| `resume_session` | attach existing thread without replay |
| `close_session` | cancel run + task, release registry; index/checkpoint survive |
| `ext_method` / `ext_notification` | method-not-found / no-op with reserved `_flowjet/` namespace |

Replay is read-only: `read_history` returns only the head checkpoint's
persisted messages and `pending_writes` messages, and `session/load` emits those
entries without resolving or discarding a pending interrupt. The thread
therefore stays resumable: a later prompt can answer the interrupt through the
existing resume path, as RFC-006 §6.2 requires.

### 5.3 `ApprovalCoordinator` (inside `agent.py`)

```python
async def resolve_approval(state, event: InterruptWaiting, client,
                           *, timeout: float) -> tuple[dict[str, Any], bool]: ...
```

- Emits a pending `tool_call`/`tool_call_update` from `event.action_requests`
  (or a generic pending tool call when no detail exists), then calls
  `client.request_permission(session_id, tool_call=..., options=...)`.
- `session/request_permission` is a core client method with no
  `ClientCapabilities` flag in SDK 0.12.1 (RFC-006 §A.2.2), so it is gated on
  the SDK client connection itself rather than a capability flag: with no
  client connection the coordinator produces no approval. This matches
  RFC-006 §5.3 and does not relax the §7.4 / `elicitation` gates.
- `asyncio.wait_for` bounds it; `TimeoutError`, `ConnectionError`, and
  `RequestError` become an explicit rejection.
- Maps `outcome="selected"` + option kind to `approve`/`reject` decisions;
  `outcome="cancelled"` → reject. Returns a `Command(resume=...)`-shaped
  `resume_value` keyed by interrupt id for multiple interrupts, plain
  `{"decisions": [...]}` for one, and a `denied` flag for `stop_reason`.

---

## 6. Implementation Details

### 6.1 Turn projection (RFC-006 §7.1)

Keep the existing event→update mapping from `agent.py` (`RunStarted`,
`Progress`, `Narration`, `ToolStarted`, `ToolCompleted`, `OutputTextDelta`,
`InterruptWaiting`, `RunCompleted`, `RunFailed`) and add:

1. All chunks of one assistant message get `message_id = new_message_id()`.
2. `user_message_chunk` echoes the prompt's own content blocks at turn start.
3. `available_commands_update` once per session after establishment.
4. `session_info_update` when a title is first derived from the first user text
   (truncated to 72 chars, following `cli/threads.py` preview convention).
5. `current_mode_update`/`config_option_update` after changes.
6. If `RunCompleted` carries final text never streamed, emit it as a message chunk.
7. Every emission goes through `state.emit_lock`.

### 6.2 Prompt content flattening

`_extract_prompt_text` keeps text, embedded text-resource, resource-link URIs,
and image captions; `_extract_prompt_attachments` keeps `image/*`; audio blocks
raise `RequestError.invalid_params` because audio is not advertised. This makes
`prompt_capabilities=PromptCapabilities(image=True, embedded_context=True,
audio=False)` honest.

### 6.3 Approval resume loop

`InterruptWaiting` with no `ask_user` questions and non-empty `interrupt_ids`
is an approval escalation (RFC-006 §8.1). `_drive()` pauses the event stream,
calls `resolve_approval`, then drives a second `stream_run` with
`resume_value=<decisions>` on the **same** `RunRequest` (new `run_id`), so
`SessionAdmission`/pool serialize the two runs as one observable turn from the
client's perspective. `ctx.denied` with no output in the turn →
`stop_reason="refusal"`. `ask_user` interrupts keep the existing clarification
channel; when `client_capabilities.elicitation` is advertised, additionally
attempt `create_elicitation` with `ElicitationFormSessionMode` and fall back to
the baseline chunk on ANY failure.

**Stop reasons (RFC-006 §7.2, §A.3.1 C-08)**: `stop_reason` reports the actual
outcome and never guesses. `cancelled` comes from `asyncio.CancelledError` in
`prompt` or `RunFailed(code="cancelled")` in `_drive`; `refusal` from a denied
approval with no output in the turn; `end_turn` from normal completion,
clarification pauses, and non-cancelled `RunFailed` (§7.2 defines no failure
stop reason). `max_tokens` and `max_turn_requests` are emitted only
when the runtime reports truncation; the pinned SDK/runtime event vocabulary
exposes no truncation signal, so they are left unproduced rather than
fabricated (RFC-006 §4 principle 4).

### 6.4 Error strategy

| Category | Handling |
|---|---|
| Non-empty `mcp_servers` | `RequestError.invalid_params({"unsupported": [...]})` |
| Unknown session | `RequestError.resource_not_found(uri=session_id)` |
| `authenticate` | `RequestError.auth_required()` |
| Unknown mode / config option / audio block | `RequestError.invalid_params` |
| Unknown extension method | `RequestError.method_not_found(f"_{name}")` |
| Concurrent prompt | `RequestError.invalid_request({"reason": "turn_in_flight"})` |
| No store (degradation) | `RequestError.internal_error({"details": "session store unavailable"})` |
| Runtime `RunFailed` | error message chunk; traceback stays server-side |
| Notification-handler failures | local cleanup first (SDK swallows them) |

### 6.5 Capability advertisement

`load_session`, `session_capabilities.list`, and `additional_directories` are
advertised when a store is available; `fork`, `resume`, `close` additionally
require `use_unstable_protocol` (and a store).
`mcp_capabilities` all false, `auth_methods=[]`, `prompt_capabilities` per §6.2,
`SessionModeState(current_mode_id, available_modes=agent|ask)` per
`SERVER_PROFILE.allowed_modes`, and one select config option
`clarification_format` (markdown/json/both).

**Conformance with §5.3 / §6.2**: §5.3 conditions `loadSession` and history
replay on an available session store; §6.2 forbids claiming replay and requires
reporting degradation when none exists. With a store, `loadSession` is
advertised and `session/load` replays persisted history before returning;
without one, `loadSession` is not advertised and §6.4's degradation error is
reported. `additional_directories` and `session_capabilities.list` follow the
same store condition.

**Client capability gates (§5.3, §7.4)**: `create_elicitation` is gated on
`client_capabilities.elicitation` being advertised; the call uses
`ElicitationFormSessionMode`, so `elicitation.form` is the applicable
sub-capability (§6.3, §A.2.2). No `fs/*` or `terminal/*`
wrappers are implemented (§1.2); if operator opt-in wrappers are added, each
call MUST check `client_capabilities.fs.read_text_file`, `fs.write_text_file`,
or `terminal` before invoking the SDK route — the terminal routes degrade
silently rather than erroring, so the check is the only reliable guard.
`session/request_permission` has no capability flag in 0.12.1 (§A.2.2) and is
gated on the SDK client connection itself with fail-closed handling (§5.3).

### 6.6 Authentication

`server/http/auth.py` gains `verify_bearer(authorization, expected) -> bool`
shared by `require_api_key` and the WS route. `create_acp_router(acp_server, *,
api_key)` checks the header before `handle_asgi_websocket`, closing with
`websocket.close(code=1008)` (pre-accept → HTTP 403), i.e. before `initialize`.

---

## 7. Error Handling

`RequestError` from `acp.exceptions` is the single error channel; the SDK's
`Connection._execute_request` converts it to a JSON-RPC error object. Handlers
must keep `**kwargs` for flattened `_meta`. Notification handlers cannot
propagate errors, so `cancel` performs local cleanup before awaiting backend
calls, inside `try/except Exception` with `logger.debug`.

---

## 8. Configuration

| Option | Default | Description |
|--------|---------|-------------|
| `acp_unstable_protocol: bool` | `True` | Operator toggle for `use_unstable_protocol` (RFC-006 §5.1) |
| `acp_approval_timeout: float` | `300.0` | Bound for `session/request_permission`; 0 = wait indefinitely |
| `acp_session_page_size: int` | `50` | Page size for `session/list` |

All use the `FLOWJET_` env prefix. The session index lives at
`<home>/data/sessions.json` with `home` from the existing `FLOWJET_HOME`
setting. `create_app` wires the settings into `FlowJetAcpServer` and
`build_acp_agent_factory`.

---

## 9. Testing Strategy

### 9.1 Unit Tests

| Component | Test Focus |
|-----------|------------|
| `core/sessions.py` | Index round-trip, cursor, cwd filter, ISO timestamps; `InMemorySessionStore` |
| `CheckpointSessionStore` | portable `alist` paging/dedupe/ordering, `read_history` tolerance, copy fallback |
| `server/acp/connection.py` | unstable flag reaches `AgentSideConnection`; registry lifecycle |
| `server/acp/session.py` | `require`, emission lock, release/cancel |
| `FlowJetAcpAgent` methods | capabilities, modes/config, MCP rejection, errors, fork/resume/close, cancel run id |
| projection | 10 variants, `messageId` sharing, stop reasons, usage, final text |
| approval | selected/cancelled/timeout → decisions, `refusal`, elicitation fallback |

### 9.2 Integration Tests

Extend `tests/integration/acp/test_acp_websocket.py` with a factory fixture
that injects `InMemorySessionStore`, `Settings`, and the unstable flag; assert
capability shapes, error codes, unstable methods reachable/disabled, auth on
upgrade, `session/load` replay, `session/list` cursor, and cancellation.
Invert the unstable assertions in `examples/e2e_acp_websocket.py`.

### 9.3 Test Utilities

Register no new pytest markers (`--strict-markers`). Use
`@pytest.mark.asyncio`, `_RecordingClient`-style fakes with all 13 Client
methods, and `TestClient.websocket_connect("/acp", headers=...)`.
Run focused suites with `env -u VIRTUAL_ENV uv run python -m pytest <path> -q`.

---

## 10. Coding Plan

**Total Tasks**: 14
**Estimated Files**: 7 new / 12 modified

### 10.1 Task Breakdown

#### Task 1: Session types, protocol, index
**Action**: Create · **File(s)**: `src/flowjet/core/sessions.py`
**Guide Section**: §4.1
**Deliverables**: the four types, `SessionIndex`, `InMemorySessionStore`.
**Dependencies**: none.

#### Task 2: Portable checkpoint store
**Action**: Create · **File(s)**: `src/flowjet/core/runtime/isolation/session_store.py`, `.../isolation/__init__.py`, `src/flowjet/core/bridges/base.py`, `.../isolation/backend.py`
**Guide Section**: §4.2
**Deliverables**: `CheckpointSessionStore`, builder attachment, backend `session_store` attribute.
**Dependencies**: Task 1.

#### Task 3: Approval escalation event plumbing
**Action**: Modify · **File(s)**: `src/flowjet/core/events.py`, `src/flowjet/core/bridges/nano/mapping.py`
**Guide Section**: §6.3
**Deliverables**: `InterruptWaiting.action_requests`, propagation from interrupt values.
**Dependencies**: none.

#### Task 4: Owned connection construction + configuration
**Action**: Create/Modify · **File(s)**: `src/flowjet/server/acp/connection.py`, `src/flowjet/server/config.py`, `src/flowjet/server/acp/__init__.py`
**Guide Section**: §5.1, §8
**Deliverables**: three subclasses, four settings, exports.
**Dependencies**: none.

#### Task 5: Bearer auth seam + app wiring
**Action**: Modify · **File(s)**: `src/flowjet/server/http/auth.py`, `src/flowjet/server/acp/routes.py`, `src/flowjet/server/http/app.py`
**Guide Section**: §6.6
**Deliverables**: `verify_bearer`, WS rejection, `create_app` injection/wiring.
**Dependencies**: Task 4.

#### Task 6: Session registry
**Action**: Create · **File(s)**: `src/flowjet/server/acp/session.py`
**Guide Section**: §4.3
**Deliverables**: `SessionState`, `SessionRegistry`.
**Dependencies**: Task 1.

#### Task 7: Agent rewrite
**Action**: Rewrite · **File(s)**: `src/flowjet/server/acp/agent.py`
**Guide Section**: §5.2, §6.1–§6.5, §7
**Deliverables**: all handlers, projection, approval coordinator, factory.
**Dependencies**: Tasks 1–6.

#### Task 8: Unit tests for session layer
**Action**: Create · **File(s)**: `tests/unit/server/test_acp_sessions.py`
**Guide Section**: §9.1
**Dependencies**: Tasks 1–2.

#### Task 9: Unit tests for agent contract
**Action**: Create · **File(s)**: `tests/unit/server/test_acp_contract.py`
**Guide Section**: §9.1
**Dependencies**: Tasks 4, 6, 7.

#### Task 10: Unit tests for projection and approval
**Action**: Create · **File(s)**: `tests/unit/server/test_acp_projection.py`
**Guide Section**: §9.1
**Dependencies**: Task 7.

#### Task 11: Integration tests + example assertions
**Action**: Modify/Create · **File(s)**: `tests/integration/acp/test_acp_websocket.py`, `examples/e2e_acp_websocket.py`
**Guide Section**: §9.2
**Dependencies**: Tasks 5, 7.

#### Task 12: Format / lint / typecheck
**Action**: Verify · **Guide Section**: §10.3

#### Task 13: Full test suite
**Action**: Verify · **Guide Section**: §10.3

#### Task 14: Spec validation (`specs-refine`, guide validation)
**Action**: Verify · **Guide Section**: §10.3

### 10.2 Execution Order

1 → 2 → 3 → 4 → 5 → 6 → 7 → 8 → 9 → 10 → 11 → 12 → 13 → 14.

### 10.3 Verification Checklist

- [x] All tasks completed
- [x] `make check` passes
- [x] `make test-unit`, `make test-server`, `make test-integration` pass
- [x] RFC-006 requirements covered (see Appendix A)

---

## 11. Migration / Compatibility

### 11.1 Breaking Changes

- `/acp` now requires the same bearer token as `/v1` when `FLOWJET_API_KEY` is set.
- `session/fork`, `session/resume`, `session/close` become reachable by default.
- Non-empty `mcp_servers`, unknown sessions/modes/options, and unknown
  extension methods now return JSON-RPC errors instead of empty successes.
- `FlowJetAcpAgent.__init__` requires a `SessionRegistry`; callers must use
  `build_acp_agent_factory`.

### 11.2 Migration Path

`create_app` and `build_acp_agent_factory` are the only wiring points; external
callers constructing `FlowJetAcpAgent` directly (tests) must pass `registry`.
Setting `FLOWJET_ACP_UNSTABLE_PROTOCOL=false` restores the previous `-32601`
behavior. Deployments without a checkpointer get honest degradation.

---

## Appendix A: RFC Requirement Mapping

| RFC Requirement | Guide Section | Implementation |
|-----------------|---------------|----------------|
| §4 design principles | §4.2, §5.3, §6.4, §6.5 | Tasks 6, 7 |
| §5.1 owned connection construction | §5.1, §8 | Task 4, 5 |
| §5.2 12 method obligations | §5.2 | Task 7 |
| §5.3 capability advertisement + gates | §5.3, §6.5 | Task 7 |
| §6.1 session registry + serialization | §4.3 | Task 6 |
| §6.2 session store, replay, paging, resumability | §4.1, §4.2, §5.2, §6.1 | Tasks 1, 2, 7 |
| §6.3 fork/resume/close | §5.2 | Task 7 |
| §7.1 projection + variants | §6.1 | Task 7 |
| §7.2 stop reasons + elicitation | §5.2, §6.3 | Task 7 |
| §7.3 MCP rejection | §6.4 | Task 7 |
| §7.4 client fs/terminal gating | §1.2, §6.5 | Task 7 |
| §7.5 auth + errors | §6.4, §6.6 | Tasks 5, 7 |
| §8 examples (approval escalation, load with replay) | §4.2, §5.2, §5.3, §6.3 | Tasks 3, 7, 8 |
| §9 relationship to other RFCs | header, §2.2 | Task 1 |
| §10 open questions | §1.2, §4.1, §4.2, §6.3, §8 | Task 7 |
| §11 conclusion (non-normative) | §1.1 | — |
| §A.1 / §A.2 evidence baseline | §1.2, §2.4 | Task 1 |
| §A.3.1 C-08 stop reasons | §5.2, §6.3 | Task 7 |
| §A.4 requirements completeness | all | Tasks 1–11 |
| §A.5 SDK 1.x upgrade (out of scope) | §1.2, §2.4 | — |
| Appendix A C-01…C-13, S-01…S-05 | all | Tasks 1–11 |

---

## Appendix B: Revision History

| Date | RFC Version | Changes |
|------|-------------|---------|
| 2026-12-07 | RFC-006 Draft | Initial guide |
| 2026-12-07 | RFC-006 Draft | impl-validate-guide fixes: `loadSession` conformance with conditional §5.3, stop reasons and replay resumability, client capability gates, spec-compliance wording, full Appendix A mapping |
