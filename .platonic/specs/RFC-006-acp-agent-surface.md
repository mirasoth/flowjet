# RFC-006: ACP Agent Surface

**Status**: Draft
**Authors**: FlowJet
**Created**: 2026-12-07
**Last Updated**: 2026-12-07
**Depends on**: [RFC-001](RFC-001-openai-compatible-api.md), [RFC-002](RFC-002-isolated-thread-pool-runtime.md), [RFC-003](RFC-003-production-isolation-hardening.md)
**Supersedes**: —
**Kind**: Architecture Design

---

## 1. Abstract

FlowJet exposes a second server surface beside the OpenAI-compatible API: an
**Agent Client Protocol (ACP)** agent at `/acp`, implemented against the
`agent-client-protocol` Python SDK. This RFC defines the contract that surface
MUST satisfy: which protocol methods it answers, which `session/update`
variants it emits, how session state and history are sourced, how tool
approval is delegated to the host runtime's approval gate, and which client
capabilities it may use. It fixes the boundary of "complete ACP support" as
*every method the SDK routes*, and makes every advertised capability
honest — advertised means implemented, and unimplemented means rejected
loudly rather than silently ignored.

---

## 2. Scope and Non-Goals

### 2.1 Scope

This RFC defines:

- The agent-side method surface, including the SDK's unstable-gated methods
  and the transport seam required to enable them.
- Capability advertisement rules and the resulting obligations.
- Session lifecycle semantics: creation, history replay, listing and
  pagination, fork, resume, close, and cancellation.
- The projection contract from Agent Runtime Events to ACP `session/update`
  notifications, including `stop_reason` and usage mapping.
- Tool-approval delegation: how a host approval escalation becomes
  `session/request_permission` and how the client's answer resumes the turn.
- Clarification egress, including the ACP-native elicitation channel.
- The posture for MCP servers and for client-side filesystem / terminal
  capabilities.
- Authentication posture and error semantics for the ACP endpoint.

### 2.2 Non-Goals

This RFC does **not** define:

- Method strings that the SDK declares but never routes (`session/delete`,
  `logout`, `providers/*`, `nes/*`, `document/did*`, `mcp/message`).
  Answering them would require owning a private router and tracking SDK
  internals; they remain `-32601` by design.
- MCP client support. FlowJet has no MCP client; wiring one is a separate
  design.
- Client-side filesystem or terminal execution as the default tool path
  (see §7.4).
- The host runtime's approval *policy* — deny rules, safety tiers, and the
  veritas decision leg belong to soothe. FlowJet decides only whether a human
  is attached and how the answer is delivered.
- Implementation sequencing, module layout, and test plans; those belong in
  an implementation guide.

---

## 3. Background & Motivation

The ACP surface exists so editor and IDE clients can drive the same
nano-backed runtime that the OpenAI-compatible API drives, with the client's
working directory as the session workspace. The first implementation covers
the happy path — `initialize`, `session/new`, `session/prompt` with streamed
updates, and `session/cancel` — but it is partial in ways that are invisible
to clients:

- **Capabilities are under-advertised.** `initialize` advertises only
  `loadSession`. Prompt capabilities, session capabilities, and auth are left
  at their defaults, and the client's own capabilities are accepted and
  discarded — so nothing downstream can gate on what the client supports.
- **History is not replayed.** `session/load` records the session id and
  working directory and returns an empty response. Thread state does exist in
  the checkpointer, but the runtime backend protocol exposes no accessor, so
  the surface cannot read it.
- **Session listing is connection-scoped.** `session/list` reports only the
  sessions created on the current connection, ignores the `cwd` filter and
  `cursor`, and can report a non-absolute `cwd`.
- **Unstable methods are unreachable.** `session/fork`, `session/resume`, and
  `session/close` are implemented on the agent but the SDK marks them
  unstable, and the server's connection construction does not enable the
  unstable protocol — so clients receive `-32601`.
- **There is no approval path.** Tool approval is never requested from the
  client, and no host approval escalation is surfaced as a resumable pause.
- **MCP servers are silently dropped.** Session-setup calls accept an MCP
  server list and never read it, so a client that configured servers believes
  they are live.
- **Cancellation is partially ineffective.** The surface cancels the local
  task and then asks the backend to cancel by *session* id, while the
  isolation pool cancels by *run* id — so the pool-level cancel is a no-op.
- **The endpoint is unauthenticated**, unlike the OpenAI-compatible routes.

Each of these is a contract violation rather than a missing feature: a client
that trusts the advertisement or the silence behaves incorrectly. This RFC
closes them by making the surface's advertised contract exact.

---

## 4. Design Principles

1. **Advertise what is implemented.** A capability flag is a promise. If the
   surface cannot honor it, it MUST NOT be advertised.
2. **Reject loudly, never silently.** An unsupported request (non-empty MCP
   server list, unknown config option, unusable mode change) MUST produce a
   JSON-RPC error. Silently accepting and ignoring is a defect.
3. **The host owns policy; flowjet owns delivery.** Approval rules, safety
   tiers, and clarification semantics stay in the host runtime. FlowJet
   decides whether a human is attached and how an answer reaches the graph.
4. **No fabricated content.** Replay and projection emit only what the
   runtime or the persisted state actually contains. Missing detail is
   preferable to invented detail.
5. **Degrade honestly.** When persistence is unavailable, the surface reports
   reduced capabilities rather than pretending the reduced behavior is full.
6. **Fail closed on approval.** An unanswered or timed-out approval is a
   denial. A surface MUST NOT inherit a fail-open default from a lower layer.

---

## 5. Transport and Method Surface

### 5.1 Enabling the unstable protocol

The SDK gates `session/fork`, `session/resume`, and `session/close` behind a
construction-time flag on the agent-side connection; when the flag is off, the
router warns and answers `-32601`. The SDK's HTTP/WebSocket server core
constructs that connection without exposing the flag.

The ACP surface MUST therefore own its connection construction and MUST
enable the unstable protocol by default. An operator MUST be able to disable
it (restoring `-32601` for the three methods) through configuration.

The WebSocket transport is the primary surface. Streamable HTTP (POST plus
SSE) is optional; if provided, it MUST enable the unstable protocol on the
same terms. The surface MUST NOT depend on SDK-private routing internals for
the WebSocket path.

### 5.2 Method obligations

For every method the SDK routes, the surface MUST answer without
`-32601` when the corresponding capability is advertised:

| Method | Obligation |
|---|---|
| `initialize` | Negotiate the protocol version, advertise capabilities per §5.3, and retain the client's capabilities and info for the connection's lifetime |
| `session/new` | Mint a session id, record the working directory and additional directories, validate MCP servers (§7.3), and return the session's modes and config options |
| `session/load` | Replay the persisted conversation as `session/update` notifications **before** returning, then return modes and config options |
| `session/list` | Enumerate persisted sessions with `cwd`, `title`, and `updatedAt`; honor the `cwd` filter and `cursor`; return `nextCursor` when more remain |
| `session/prompt` | Drive one turn, stream updates, and return `stop_reason` plus usage |
| `session/cancel` | Cancel the in-flight turn — locally **and** in the isolation pool — so the turn ends with `stop_reason: "cancelled"` |
| `session/set_mode` | Apply a session mode, or reject with a reason when the runtime forbids the change |
| `session/set_config_option` | Apply one option and return the **full** option list |
| `authenticate` | Reject with an authentication-required error when no auth method is advertised |
| `session/fork` | Create a new session whose thread state is a copy of the source's |
| `session/resume` | Attach to an existing session's thread without replaying history |
| `session/close` | Cancel any in-flight turn and release the session's in-memory state; persisted thread state MUST survive |

### 5.3 Capability advertisement

- `loadSession` MUST be advertised when a session store is available, and
  history replay is mandatory in that case (§6.2). When no store is available,
  `loadSession` MUST NOT be advertised and the degradation MUST be reported
  (§6.2).
- Prompt capabilities MUST reflect what the turn actually accepts. Image
  content is accepted; audio is not. Embedded-context support MAY be
  advertised only if resource content blocks are flattened into the turn
  input.
- Session capabilities (`list`, `fork`, `resume`, `close`,
  `additionalDirectories`) MUST each be advertised only when implemented.
  `list` MUST NOT be advertised when no session store is available.
- MCP capabilities MUST all be false (§7.3).
- No auth methods are advertised (§7.5).
- The surface MUST retain the client's advertised capabilities and MUST gate
  every client-side call that has a corresponding `ClientCapabilities` flag
  (`fs/*`, `terminal/*`, `elicitation/*`) on that flag. It MUST NOT call such
  a method when the flag is absent. `session/request_permission` has no
  capability flag in SDK 0.12.1 (§A.2.2): as a core client method it is routed
  on the client connection itself, and the surface MUST fail closed when that
  connection or its response is unavailable (§8.1).

---

## 6. Sessions, State, and History

### 6.1 Session state

Per-connection session state is a registry keyed by session id, holding the
working directory, additional directories, current mode, config options,
title, MCP servers, and the active turn's run id and task. It replaces
ad-hoc per-connection collections.

The surface MUST serialize `session/update` emission per session. The SDK
preserves outbound wire order per connection but dispatches inbound work
concurrently, so per-session ordering is the agent's responsibility. A second
`session/prompt` on a session with an in-flight turn MUST be rejected rather
than interleaved.

### 6.2 History and listing

Session history and session metadata MUST be sourced from the runtime's
persisted thread state, not from per-connection memory.

- A **session store** MUST be exposed as an optional capability of the
  runtime backend, so surfaces can read history and enumerate sessions
  without reaching into worker internals. Its interface is:

```python
class SessionStore(Protocol):
    async def list_sessions(
        self, *, cwd: str | None, cursor: str | None, limit: int
    ) -> SessionPage: ...
    async def read_history(self, session_id: str) -> list[HistoryEntry]: ...
    async def copy_session(self, source_id: str, target_id: str) -> None: ...
```

- The store MUST use the checkpointer's portable API rather than
  store-specific SQL, so both supported durability backends work. It MUST
  open its own read handle on the surface's event loop; worker-owned handles
  are untouched.
- Thread enumeration via the checkpointer's list API is checkpoint-scoped,
  not thread-scoped. The store MUST therefore page checkpoints, deduplicate
  by thread, and derive its own ordering from checkpoint timestamps. Session
  cursors MUST encode a checkpoint position.
- Session metadata that is not part of graph state (working directory,
  additional directories, title, mode) MUST be persisted with the thread so
  that listing and loading survive a restart. If persisting it alongside
  checkpoint state proves unreliable, a flowjet-owned session index is the
  sanctioned fallback — but there MUST be exactly one source of truth.
- `session/load` replay MUST emit only what the persisted state contains.
  A pending interrupt MUST leave the session resumable.
- When no session store is available, the surface MUST NOT advertise session
  listing, MUST NOT claim replay, and MUST report the degradation rather than
  presenting connection-scoped behavior as persisted behavior.

### 6.3 Fork, resume, close

- `session/fork` MUST produce a new session id whose thread state is a copy
  of the source's, and MUST record the fork's own working directory. The
  source session MUST be unaffected.
- `session/resume` MUST attach to the existing thread. It does not replay
  history; `session/load` is the replaying entry point.
- `session/close` MUST NOT delete persisted thread state. A later
  `session/load` of the same id MUST still succeed.

---

## 7. Turn Projection, Approval, and Client Capabilities

### 7.1 Projection contract

The surface MUST map Agent Runtime Events onto ACP notifications as follows,
and MUST NOT emit a variant for which it has no data source.

| Runtime signal | ACP notification |
|---|---|
| Committed output text | `agent_message_chunk` |
| Uncommitted narration | `agent_thought_chunk` |
| Run start | `agent_thought_chunk`; plus `session_info_update` when the session title is first derived |
| Plan / step progress | `plan` (full-replacement entry list) |
| Tool start, in-flight argument refresh, tool completion | `tool_call` / `tool_call_update`, carrying `content` (diff or content blocks), `locations`, and raw input/output where known |
| Clarification pause | Clarification content per §7.2 |
| Approval escalation | `tool_call` in a pending state, then `session/request_permission`, then `tool_call_update` |
| Turn usage | `PromptResponse.usage` with every field the runtime provides, plus `usage_update` when a context-window size is resolvable |
| Run failure | An error message chunk; the traceback stays server-side |

Additional rules:

- All chunks of one assistant message MUST share a `messageId`; a new turn
  MUST use a new id.
- The prompt's own content blocks SHOULD be echoed as `user_message_chunk` at
  turn start, and MUST be used for history replay.
- `available_commands_update` MUST be emitted once per session after
  establishment. An empty command list is a valid advertisement; omitting the
  update is not.
- `current_mode_update` and `config_option_update` MUST follow mode and
  config changes.
- `plan_update` and `plan_removed` require the client's plan capability. With
  no plan-document source, the surface MUST NOT emit them.
- If a backend completes a turn without streaming text, the surface MUST
  still emit the final text as a message chunk.
- The surface MUST NOT emit a terminal-content reference to a client terminal
  unless a terminal was actually created through the client (§7.4).

### 7.2 Stop reasons and clarification

`stop_reason` MUST reflect the turn's actual outcome:

- `cancelled` — the turn was cancelled by the client.
- `end_turn` — normal completion, and also a clarification pause (the next
  prompt is the answer).
- `refusal` — the turn ended because an approval escalation was denied and no
  further work remained.
- `max_tokens` / `max_turn_requests` — only when the runtime reports
  truncation; the surface MUST NOT guess.

The existing clarification content policy (Markdown, structured JSON
resource, or both) remains the baseline. When the client advertises
elicitation, the surface SHOULD additionally use the ACP-native elicitation
channel for the same questions, and MUST fall back to the baseline channel
when the client does not support it — a clarification MUST NOT fail the turn.
The one-way contract (the next prompt text is the answer) remains valid.

### 7.3 MCP servers

The surface MUST NOT advertise MCP capabilities and MUST reject a non-empty
MCP server list on session establishment, fork, and resume with an
invalid-params error naming the unsupported servers. An empty list remains
valid. Accepting a list and ignoring it is prohibited.

### 7.4 Client filesystem and terminal capabilities

FlowJet executes tools server-side inside a resolved workspace and, when
configured, inside a sandbox. Routing tool reads, writes, or commands through
the client's filesystem or terminal would move execution to the client's
machine and bypass workspace confinement and sandbox policy.

The surface therefore MUST NOT use client filesystem or terminal methods as
the tool execution path. It MAY implement capability-gated wrappers behind
explicit operator opt-in, and even then MUST NOT make them the default. Every
call MUST be gated on the corresponding advertised client capability — the
SDK's terminal routes degrade silently rather than erroring, so capability
checks are the only reliable guard.

### 7.5 Authentication and errors

- The ACP endpoint MUST apply the same bearer-authentication posture as the
  OpenAI-compatible routes, including for WebSocket upgrades, and MUST reject
  an unauthenticated connection before `initialize`.
- With no auth methods advertised, `authenticate` MUST return an
  authentication-required error rather than an empty success.
- Handlers MUST tolerate unknown `_meta` keys, which the SDK flattens into
  handler keyword arguments.
- Unknown extension methods MUST return method-not-found rather than an empty
  result; a reserved namespace is available for flowjet-owned extensions.
- Notification-handler failures are swallowed by the SDK, so cancellation
  MUST perform its local cleanup regardless of client-side errors.
- Session-scoped requests for unknown sessions MUST return resource-not-found.

---

## 8. Examples

### 8.1 Approval escalation

1. The client establishes a session with approval enabled.
2. The host approval gate escalates a mutating tool call and suspends the
   graph.
3. The surface emits a pending `tool_call`, then issues
   `session/request_permission` with the pending call and the option set.
4. The client answers `selected` with an allow-once option.
5. The surface resumes the same turn with an explicit approval decision; the
   tool executes and a `tool_call_update` reports completion.
6. The turn continues and returns `stop_reason: "end_turn"`.

A rejection at step 4 resumes with an explicit rejection, so the tool does
not execute and the runtime receives an instructive error for that call. A
timeout MUST be delivered as a rejection, never as an approval.

### 8.2 Load with replay

1. The client calls `session/load` for a session with prior turns.
2. The surface reads persisted history and emits `user_message_chunk`,
   `agent_message_chunk`, and tool-call notifications for what was recorded.
3. Only then does it return the load response with modes and config options.
4. A subsequent `session/prompt` continues the same thread.

---

## 9. Relationship to Other RFCs

- **[RFC-001](RFC-001-openai-compatible-api.md)**: defines the sibling
  OpenAI-compatible surface, the Agent Runtime Protocol, the runtime event
  vocabulary, and the session/thread mapping this surface reuses. Both
  surfaces drive the same backend; neither owns the runtime.
- **[RFC-002](RFC-002-isolated-thread-pool-runtime.md)**: defines the
  isolation pool, per-session admission, and the workspace resolver. This RFC
  depends on the pool's run-id cancellation semantics and on admission
  serializing one turn per session.
- **[RFC-003](RFC-003-production-isolation-hardening.md)**: defines
  checkpointer policy and durability. This RFC's session store depends on
  that policy being enabled, and degrades honestly when it is not.

---

## 10. Open Questions

- Is Streamable HTTP (POST plus SSE) part of the required surface, or is the
  WebSocket transport sufficient? The unstable-protocol seam is clean for
  WebSocket and requires SDK-internal coupling for HTTP.
- Does run-config metadata reliably persist into checkpoint metadata on both
  supported durability backends, and is it queryable? If not, the session
  index fallback applies.
- Is a main-loop read handle on the checkpointer safe alongside worker
  writes under both backends?
- Does resuming a turn mid-approval (a second run within one prompt) produce
  an observable turn-commit boundary? The isolation backend commits the
  workspace per run.
- Should approval timeouts be bounded by default, or wait indefinitely like
  `session/prompt`?

---

## 11. Conclusion

FlowJet's ACP surface becomes a contract rather than a best-effort bridge:
every routed method is answered, every advertised capability is implemented,
history and listing come from persisted state, approval is delegated to the
host gate and delivered through the protocol's own permission request, and
everything unsupported is rejected loudly. The boundary of "complete" is
explicit — the SDK's routed method surface — so the remaining gaps are known
and named rather than discovered by clients.

> **The ACP surface's promise is exactness: advertise it, implement it, or
> reject it — never accept it and ignore it.**

---

## Appendix A: Gap Inventory for Complete ACP Support

This appendix is a descriptive, evidence-backed inventory of the baseline
implementation against the target defined in §5–§8. Normative requirements
remain in those sections; the appendix records what was verified, what is
missing, and where each item is closed. It is a traceability artifact, not an
implementation sequence (sequencing belongs to an implementation guide per
§2.2).

### A.1 Baseline and definition of "complete"

The evidence baseline is the installed `agent-client-protocol` **0.12.1**
(`PROTOCOL_VERSION = 1`), which is what `pyproject.toml:41` pins via
`agent-client-protocol[http]>=0.12.1,<1.0.0`. PyPI's latest stable release is
1.1.0; see §A.5 for the upgrade implications.

"Complete ACP support" means, for this pinned SDK version:

1. **Every method the SDK actually routes**, including the unstable-gated
   `session/fork`, `session/resume`, and `session/close`, plus the extension
   hooks (§5.1, §5.2). Method strings the SDK declares but never routes stay
   `-32601` by design (§2.2).
2. **All `session/update` variants in the schema union**, emitted where a data
   source exists and honestly omitted where none exists (§7.1).
3. **Applicable client callbacks** — `elicitation/*` and any `fs/*` /
   `terminal/*` wrappers gated on the client's advertised capabilities, plus
   the core `session/request_permission` method (no capability flag in 0.12.1)
   served by a fail-closed approval path (§5.3, §7.2, §7.4, §8.1).
4. **Exact capability advertisement**: advertised means implemented, and
   unsupported means rejected loudly (§4).

### A.2 Verified SDK interface surface

#### A.2.1 Routed methods

`build_agent_router()` registers **11 requests and 1 notification**; all routes
are non-optional. The `_method` extension request and notification hooks are
also registered.

| Method | Kind | Handler | Unstable | Baseline |
|---|---|---|---|---|
| `initialize` | request | `initialize` | – | implemented |
| `session/new` | request | `new_session` | – | implemented |
| `session/load` | request | `load_session` | – | implemented |
| `session/list` | request | `list_sessions` | – | implemented |
| `session/close` | request | `close_session` | yes | implemented |
| `session/set_mode` | request | `set_session_mode` | – | implemented |
| `session/prompt` | request | `prompt` | – | implemented |
| `session/set_config_option` | request | generated wrapper | – | implemented |
| `authenticate` | request | `authenticate` | – | implemented |
| `session/fork` | request | `fork_session` | yes | implemented |
| `session/resume` | request | `resume_session` | yes | implemented |
| `session/cancel` | notification | `cancel` | – | implemented |

`AGENT_METHODS` declares 28 entries and `CLIENT_METHODS` 14. The remaining 17
declared-but-unrouted agent methods are `providers/list|set|disable`,
`nes/start|suggest|accept|reject|close`,
`document/didOpen|didChange|didClose|didSave|didFocus`, `logout`,
`session/delete`, and `mcp/message`.

#### A.2.2 Capability fields

`AgentCapabilities`: `load_session`, `prompt_capabilities`
(`audio`, `embedded_context`, `image`), `mcp_capabilities` (`acp`, `http`,
`sse`), `session_capabilities` (`additional_directories`, `close`, `delete`,
`fork`, `list`, `resume`), `auth`, `providers`, `nes`, `position_encoding`,
`field_meta`.

`ClientCapabilities`: `fs` (`read_text_file`, `write_text_file`), `terminal`,
`session` (`config_options`), `plan`, `auth`, `elicitation` (`form`, `url`),
`nes`, `position_encodings`, `field_meta`.

`InitializeResponse` also carries `auth_methods`. `NewSessionResponse`,
`LoadSessionResponse`, `ResumeSessionResponse`, and `ForkSessionResponse`
carry `modes` and `config_options`; `ListSessionsResponse` carries
`next_cursor`.

#### A.2.3 `session/update` variants

The authoritative union is `SessionNotification.update` — **13 variants**:

| Variant | Emitted today | Requirement |
|---|---|---|
| `agent_message_chunk` | yes | §7.1 |
| `agent_thought_chunk` | yes | §7.1 |
| `agent_plan_update` | yes | §7.1 |
| `tool_call` (`ToolCallStart`) | yes | §7.1 |
| `tool_call_update` (`ToolCallProgress`) | yes | §7.1 |
| `user_message_chunk` | no | §7.1, §8.2 |
| `session_info_update` | no | §7.1 |
| `available_commands_update` | no | §7.1 |
| `current_mode_update` | no | §7.1 |
| `config_option_update` | no | §7.1 |
| `usage_update` | no | §7.1 (context-window resolvable) |
| `agent_plan_content_update` | no | §7.1 (requires client plan capability) |
| `agent_plan_removed_update` | no | §7.1 (requires client plan capability) |

`acp.helpers.SessionUpdate` is a legacy helper alias covering only 9 of these;
it is not the wire contract. §7.1's "MUST NOT emit a variant for which it has
no data source" and the plan-capability gate govern the last two.

#### A.2.4 Client callbacks

`Client` exposes 13 methods: `session_update`, `request_permission`,
`create_elicitation`, `complete_elicitation`, `read_text_file`,
`write_text_file`, `create_terminal`, `terminal_output`,
`wait_for_terminal_exit`, `kill_terminal`, `release_terminal`, `ext_method`,
`ext_notification` (plus `on_connect`). The baseline uses only
`session_update`; the example client stubs `request_permission` and
`create_elicitation` but the agent never calls them.

#### A.2.5 Connection construction and unstable gating

`AcpServer` accepts only an agent factory (`app.py:160`); its internal
`ConnectionState` constructs `AgentSideConnection(agent_factory, server_side,
listening=True)` and does not pass `use_unstable_protocol`, which defaults to
`False` on that constructor. `MessageRouter` sets
`warn_unstable = unstable and not use_unstable_protocol`; a route with
`warn_unstable` issues a `UserWarning` **and raises
`RequestError.method_not_found`**, i.e. `-32601`. The three unstable methods
are therefore genuinely unreachable on the baseline — this is the evidence for
§5.1's requirement that flowjet own connection construction.

### A.3 Gap inventory

Severity classes are descriptive: **Contract** = a client that trusts the
surface behaves incorrectly; **Completeness** = part of the complete surface
is missing or under-advertised. They are not a sequencing order.

#### A.3.1 Contract gaps

| ID | Baseline (verified) | Target |
|---|---|---|
| C-01 | `cancel` calls `backend.delete_run(session_id)` (`server/acp/agent.py:667-674`), but `RuntimeBackend.delete_run` takes a **run id** (`core/protocol.py:18`) and the isolation pool cancels by run id. Only the local prompt task is cancelled; `stop_reason: "cancelled"` is produced locally. | §5.2, §6.1 (registry holds the active run id) |
| C-02 | Session state is three per-connection collections (`agent.py:301-305`) on an agent instance created per connection, so `session/list` is empty after reconnect and `session/load` never validates existence (`:355-367`). | §6.1, §6.2, §7.5 |
| C-03 | `session/load` returns an empty `LoadSessionResponse` with no history replay. | §5.2, §6.2, §8.2 |
| C-04 | `session/fork` mints a new id without copying thread state (`:628-641`). | §6.3 |
| C-05 | `session/resume` registers the id without attaching to the thread (`:643-655`). | §6.3 |
| C-06 | `session/close` clears local dictionaries only; no in-flight backend run is cancelled and no session resource is released (`:657-665`). | §5.2, §6.3 |
| C-07 | `session/list` reports `cwd` as the request's `cwd or "."` rather than the session's recorded cwd, ignores `cursor`, omits `title`, `updated_at`, and `next_cursor` (`:369-375`). | §5.2, §6.2 |
| C-08 | `stop_reason` is `"end_turn"` for both a clarification pause (`:557`) and `RunFailed` (`:595`); `refusal`, `max_tokens`, and `max_turn_requests` are never produced; `usage` is populated only when `RunCompleted` carries it (`:618-626`). | §7.1, §7.2 |
| C-09 | `mcp_servers` is accepted and ignored on new/load/resume/fork; `additional_directories` is ignored in favor of `cwd`; `_meta` keys and unknown session ids are not surfaced as errors. | §7.3, §6.1, §7.5 |
| C-10 | `/acp` has no authentication dependency (`server/acp/routes.py:30-45`), while `/v1` uses `require_api_key` (`server/http/app.py:151-152`). | §7.5 |
| C-11 | The three unstable methods are unreachable (§A.2.5). | §5.1 |
| C-12 | `session/update` emission is not serialized per session and a second `session/prompt` on an active session is not rejected (`agent.py:609-616`). | §6.1 |
| C-13 | Empty successes and empty results: `set_session_mode` returns success for unadvertised modes, `set_config_option` returns `[]`, `authenticate` returns `None`, `ext_method` returns `{}`, `ext_notification` is a no-op (`:377-392`, `:676-680`). | §5.2, §7.5 |

#### A.3.2 Completeness gaps

| ID | Baseline (verified) | Target |
|---|---|---|
| S-01 | `initialize` advertises only `AgentCapabilities(load_session=True)` (`:331-333`): implemented `list`/`fork`/`resume`/`close` are not advertised, accepted image content is not advertised as a prompt capability, and no `auth_methods` or `modes`/`config_options` are returned. | §5.3 |
| S-02 | `client_capabilities` and `client_info` are accepted and discarded (`:318-324`); no client-side call is capability-gated and `fs/*`, `terminal/*` are never used. | §5.3, §7.4 |
| S-03 | Approval escalation renders `InterruptWaiting` questions as Markdown/JSON message chunks (`:556-589`); `session/request_permission` and `elicitation/*` are never called, so a host approval pause has no ACP-native answer path. | §7.1, §7.2, §8.1 |
| S-04 | 8 of the 13 `session/update` variants are never emitted (§A.2.3). | §7.1 |
| S-05 | `_extract_prompt_text` keeps only blocks with `.text` and `_extract_prompt_attachments` keeps only `image/*` (`:66-84`); resource-link, embedded-resource, and audio blocks are dropped. | §5.3, §7.1 |

### A.4 Coverage statement

Every ID in §A.3 maps to a normative section: §5.1 covers C-11; §5.2–§5.3
cover C-01, C-03, C-06, C-07, C-09, C-13, S-01, S-02, S-05; §6.1–§6.3 cover
C-02, C-04, C-05, C-12; §7.1–§7.2 cover C-08, S-03, S-04; §7.5 covers
C-10. §10's open questions remain inputs to those requirements (Streamable
HTTP, checkpoint metadata persistence, main-loop read handle, mid-approval
turn-commit boundary, approval timeout bound). The SDK version question in
§A.5 is an additional input, not a new normative requirement.

### A.5 SDK version posture

`pyproject.toml:41` excludes 1.x, so the baseline and §A.2's inventories are
0.12.1-specific. Upgrading is **breaking**, not a patch:

- **1.0.0** removes `acp.helpers` and its top-level builder exports → the 12
  imports in `server/acp/agent.py:20-32` fail and must be replaced with direct
  `acp.schema` construction (discriminator fields have defaults). Web
  transports move to Starlette and `httpx2[http2]`, so `acp.http.server` and
  `acp.ws.server` usage must be re-verified. `session/resume` and
  `session/close` become stable routes; `$/cancel_request` cancellation is
  added; v1 schema moves to 1.23.0 (stable tool-call `name`,
  `TerminalAuthMethod` replacing `EnvVarAuthMethod`, stricter elicitation
  content).
- **1.1.0** moves v1 schema to 1.35.0; `system_prompt`/`config_options` on
  the four session-setup calls, fork's `cursor_id`, and `list_sessions`'s
  `archived` now reach the wire (0.12.1 silently drops them); new unstable
  methods (`archive_session`, `unarchive_session`, `session_status`,
  `session_options`, `set_session_title`, `auth_status`) and the
  `auth_status_update` notification appear; `nes/*`, `document/did*`,
  `PlanUpdateFile` (and the schema's `file` plan update), and
  `connect_mcp`/`disconnect_mcp` are removed;
  `mcp/message` becomes stateless; a malformed `mcpServers` entry now raises.
  **Consequently §2.2's declared-but-unrouted list and §A.2.3's variant list
  are version-specific** and must be re-derived on upgrade.

"Complete ACP support" is therefore defined against exactly one pinned SDK
version at a time; a version change re-opens §A.2 and §A.3 before §5–§8 can
be considered satisfied.
