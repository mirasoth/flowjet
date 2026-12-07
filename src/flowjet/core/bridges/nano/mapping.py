"""Map soothe-nano astream chunks to Agent Runtime events.

This module owns the stream *semantics*: which chunk becomes which event,
interrupt extraction and progress synthesis. Presentation concerns (one-line
tool summaries, step labels, delta chunking, AI text extraction) live in
:mod:`flowjet.core.streaming.presentation`.
"""

from __future__ import annotations

import logging
import time
import traceback as _traceback
from collections.abc import AsyncIterator
from typing import Any

from flowjet.core.bridges.nano.interrupts import detect_pending_ask_user
from flowjet.core.bridges.nano.token_usage import TokenUsageAccumulator
from flowjet.core.events import (
    InterruptWaiting,
    Narration,
    Progress,
    RunCompleted,
    RunFailed,
    RunStarted,
    RuntimeEvent,
    ToolCompleted,
    ToolStarted,
    UsageInfo,
)
from flowjet.core.streaming.presentation import (
    AiTextExtractor,
    OutputTextChunker,
    StepProgressFormatter,
    ToolCallSummarizer,
)
from flowjet.core.streaming.tool_results import ToolResultInspector
from flowjet.core.streaming.tool_stream import ToolCallArgAccumulator

logger = logging.getLogger(__name__)

#: Minimum interval between in-flight arg refreshes for one tool call.
#: Streamed partial tool-arg JSON grows on every token, so unlimited
#: refreshes would flood the event stream; the status line / ACP tool row
#: re-renders at most once per interval per call. The first refresh after
#: ``ToolStarted`` always passes (no prior timestamp).
TOOL_ARGS_REFRESH_INTERVAL_S = 0.2

_SKIP_CUSTOM_TYPES = frozenset(
    {
        "soothe.stream.end",
        "soothe.protocol.message.received",
        "soothe.internal.policy.checked",
        "soothe.internal.plugin.health_checked",
        # Reasoning line break emitted before every LLM call. It carries no
        # user-facing text; map_custom would otherwise turn the last name
        # segment ("boundary") into a Progress/AgentThoughtChunk.
        "soothe.cognition.llm.call.boundary",
    }
)

# Host (soothe) executor emits this as a ``mode=custom`` chunk carrying
# pre-parsed tool kwargs — a structured wire event that bypasses the fragile
# ``tool_call_chunks`` partial-JSON accumulation. Handled in
# ``iter_nano_runtime_events`` (not ``map_custom``) so it can yield a real
# ``ToolStarted`` and feed the accumulator's arg overlays.
_STREAM_TOOL_CALL_UPDATE = "soothe.stream.tool_call.update"

# Host (soothe) middleware surfaces as ``<Middleware>.<phase>`` graph updates.
# The CLI renders these through ``friendly_progress``, so the synthetic payloads
# below stay in the same ``soothe.*`` vocabulary as nano's custom events.
_HOST_PHASE_EVENTS: dict[str, str] = {
    "GoalStepGuardMiddleware": "soothe.step.planned",
    "DecomposeTaskMiddleware": "soothe.step.decomposed",
    "EvalStepMiddleware": "soothe.step.evaluated",
    "WestWorldMiddleware": "soothe.step.fanned_out",
    "AskUserPromptMiddleware": "soothe.ask.requested",
    "IntakeOnlyTaskGuardMiddleware": "soothe.intake.routed",
}

# Plan bookkeeping: the todo list already drives the step line.
_QUIET_TOOLS = frozenset({"write_todos", "todo_write", "write_todo_list"})

# soothe host AutoModeMiddleware rejected a gated tool call (deny rule or
# safety escalation). The generic mapping below would collapse this event to
# a bare "rejected" Progress — one unexplained word on every client.
_TOOL_AUTO_GATE_REJECTED = "soothe.internal.tool.auto_gate.rejected"

# Fires on every turn with no user-visible content.
_SKIP_UPDATE_NODES = frozenset(
    {
        "PatchToolCallsMiddleware",
        "ProgressiveToolMiddleware",
        "WorkspaceContextMiddleware",
        "TodoListMiddleware",
        "model",
        "tools",
    }
)


def todo_step_payload(todos: list[Any]) -> dict[str, Any] | None:
    """Turn a soothe todo list into a step-progress payload.

    The agent writes its plan as todos (``write_todos``); each ``in_progress``
    item is the step the user is waiting on, which is far more informative than
    a generic "Working" line.
    """
    items = [item for item in todos if isinstance(item, dict)]
    if not items:
        return None
    total = len(items)
    done = sum(1 for item in items if str(item.get("status")) == "completed")
    current = next(
        (item for item in items if str(item.get("status")) == "in_progress"),
        None,
    )
    if current is None:
        if done == 0:
            return None
        return {
            "type": "soothe.step.progress",
            "step": done,
            "steps": total,
            "done": done,
            "status": "completed",
            "todo": "",
        }
    return {
        "type": "soothe.step.progress",
        "step": items.index(current) + 1,
        "steps": total,
        "done": done,
        "status": "in_progress",
        "todo": str(current.get("content") or ""),
    }


def _skill_names(payload: dict[str, Any]) -> list[str]:
    """Best-effort skill names from a ``SkillActivationMiddleware`` payload."""
    raw = payload.get("skill_activation")
    if isinstance(raw, dict):
        raw = raw.get("skills") or raw.get("activated") or raw.get("names") or []
    if not isinstance(raw, (list, tuple)):
        return []
    names: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            names.append(item.strip())
        elif isinstance(item, dict):
            name = item.get("name") or item.get("skill")
            if isinstance(name, str) and name.strip():
                names.append(name.strip())
    return names


def update_progress(data: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Map one soothe ``updates`` chunk to ``(dedupe_key, event_payload)``.

    Returns ``None`` for the plumbing updates that carry no user-visible step.
    """
    todos = data.get("todos")
    if isinstance(todos, list):
        payload = todo_step_payload(todos)
        if payload is not None:
            key = f"todo:{payload['step']}/{payload['steps']}:{payload['todo']}:{payload['done']}"
            return key, payload

    for node, node_payload in data.items():
        name = node.split(".")[0]
        # The todo list rides along inside the ``tools`` node update.
        if isinstance(node_payload, dict) and isinstance(node_payload.get("todos"), list):
            payload = todo_step_payload(node_payload["todos"])
            if payload is not None:
                key = (
                    f"todo:{payload['step']}/{payload['steps']}:{payload['todo']}:{payload['done']}"
                )
                return key, payload
        if name in _SKIP_UPDATE_NODES:
            continue
        event = _HOST_PHASE_EVENTS.get(name)
        if event is not None:
            phase = node.split(".", 1)[1] if "." in node else ""
            return node, {"type": event, "middleware": name, "phase": phase}
        if name == "SkillActivationMiddleware" and isinstance(node_payload, dict):
            names = _skill_names(node_payload)
            if names:
                return node, {"type": "soothe.skill.activated", "skill": ", ".join(names)}
    return None


def _auto_gate_rejected_progress(data: dict[str, Any]) -> Progress:
    """Surface the auto-approval gate's rejection with its reason.

    The raw payload (``TOOL_AUTO_GATE_REJECTED``) carries ``tool`` / ``stage``
    / ``rule_id`` / ``reason`` / ``signature``; none of it survives the
    generic event-type mapping, leaving users with a bare "rejected" step.
    The bounded one-line message below becomes the thinking step every
    downstream client (ACP agents, SSE consumers) records.
    """
    tool = str(data.get("tool") or "tool")
    stage = str(data.get("stage") or "gate")
    rule = str(data.get("rule_id") or "")
    reason = " ".join(str(data.get("reason") or "").split())
    signature = " ".join(str(data.get("signature") or "").split())
    detail = f"stage={stage}" + (f", rule={rule}" if rule else "")
    message = f"{tool} blocked by the approval gate ({detail})"
    if reason:
        message += f": {reason[:200]}"
    if signature:
        message += f" [command: {signature[:120]}]"
    return Progress(stage=tool, message=message, raw=data)


def map_custom(data: dict[str, Any]) -> Progress | None:
    event_type = str(data.get("type") or "").strip()
    if not event_type or event_type in _SKIP_CUSTOM_TYPES:
        return None
    if event_type == _STREAM_TOOL_CALL_UPDATE:
        # Handled in ``iter_nano_runtime_events`` — yields a ToolStarted /
        # Progress refresh with the pre-parsed args, never a generic Progress.
        return None
    if event_type == _TOOL_AUTO_GATE_REJECTED:
        return _auto_gate_rejected_progress(data)
    if event_type.startswith("soothe.output."):
        return None
    short = event_type[7:] if event_type.startswith("soothe.") else event_type
    parts = short.split(".")
    domain = parts[0] if parts else "agent"
    action = parts[-1] if parts else ""
    if any(k in data for k in ("prompt", "arguments", "args", "system_prompt")):
        tool = data.get("tool") or data.get("name")
        if isinstance(tool, str) and domain in {"tool", "mcp"}:
            return Progress(stage=tool, message=f"{action or 'Running'} {tool}".strip())
        return Progress(stage=domain.title(), message=action.replace("_", " ").title() or "Working")
    message = data.get("message") or data.get("action_preview") or action.replace("_", " ")
    stage = str(data.get("tool") or data.get("name") or domain).title()
    return Progress(stage=str(stage), message=str(message or "Working"), raw=data)


def _custom_token_usage(data: dict[str, Any]) -> dict[str, int] | None:
    """Extract an authoritative turn-end total from a soothe lifecycle event.

    soothe's runner publishes ``total_tokens_used`` (cumulative loop
    consumption) and an optional cache-aware ``token_usage`` breakdown on
    ``StrangeLoop*CompletedEvent`` / plan-phase / step-completed custom events
    (v1.2.7). Only the cumulative ``total_tokens_used`` counter is authoritative;
    a bare ``token_usage`` is a *per-turn* breakdown and must not replace the
    summed streamed deltas (it would undercount a multi-step goal). When a host
    forwards the cumulative counter, reconcile against it at turn end.
    """
    total = data.get("total_tokens_used")
    if total is None:
        return None
    try:
        cumulative = max(0, int(total or 0))
    except (TypeError, ValueError):
        return None
    if cumulative <= 0:
        return None

    breakdown = data.get("token_usage")
    if isinstance(breakdown, dict) and breakdown:
        from flowjet.core.bridges.nano.token_usage import _normalize

        normalized = _normalize(breakdown)
        # The cumulative counter wins over the per-turn breakdown's own total.
        normalized["total_tokens"] = cumulative
        return normalized
    return {"total_tokens": cumulative}


def _refresh_due(refreshed_at: dict[str, float], tc_id: str) -> bool:
    """True when an in-flight arg refresh may be emitted for this call.

    Rate-limits per tool call (``TOOL_ARGS_REFRESH_INTERVAL_S``) so streamed
    partial args update the status line at most once per interval instead of
    once per call. The first refresh after ``ToolStarted`` always passes.
    """
    now = time.monotonic()
    last = refreshed_at.get(tc_id)
    if last is not None and (now - last) < TOOL_ARGS_REFRESH_INTERVAL_S:
        return False
    refreshed_at[tc_id] = now
    return True


def _wire_tool_call_update(
    data: dict[str, Any],
    *,
    emitted_calls: set[str],
    refreshed_at: dict[str, float],
    tool_args: ToolCallArgAccumulator,
    started_at: dict[str, float],
) -> list[RuntimeEvent]:
    """Convert a ``soothe.stream.tool_call.update`` into ToolStarted / Progress.

    The host (soothe) executor pre-parses tool kwargs and emits them as a
    structured wire event — an efficient transit path that does not depend on
    ``tool_call_chunks`` partial-JSON accumulation. This makes that path
    first-class: a new call id yields ``ToolStarted`` (same as the
    ``messages`` path), and a repeat yields a ``Progress`` refresh so the
    status line picks up the parsed args.

    Args are also fed into ``tool_args`` overlays so the eventual
    ``ToolCompleted`` event carries them even if the ``messages``-mode chunks
    never produced parseable JSON.
    """
    tc_id = str(data.get("tool_call_id") or "").strip()
    name = str(data.get("name") or "").strip()
    args = data.get("args")
    if not isinstance(args, dict):
        args = {}
    if not tc_id:
        return []
    # Seed the accumulator's overlay so ToolCompleted (messages path) sees
    # the parsed args even if tool_call_chunks were empty or partial.
    tool_args.seed_overlay(tc_id, name=name, args=args)
    # Quiet tools (write_todos) are plan bookkeeping that already surfaces as
    # step progress — never emit a ToolStarted for them.
    if name in _QUIET_TOOLS:
        return []
    if tc_id in emitted_calls:
        # Already started via the messages path; refresh the status line with
        # the parsed args (Writing a.txt, not bare Writing), rate-limited per
        # call so repeated wire updates do not flood the event stream.
        if args and _refresh_due(refreshed_at, tc_id):
            return [
                Progress(
                    stage="Tool",
                    message=ToolCallSummarizer.summarize(name or "tool", args),
                    raw={
                        "type": "soothe.tool.started",
                        "tool": name,
                        "tool_call_id": tc_id,
                        "args": args,
                    },
                )
            ]
        return []
    emitted_calls.add(tc_id)
    started_at[tc_id] = time.monotonic()
    return [ToolStarted(tool=name or "tool", call_id=tc_id, args=args or None)]


def extract_ask_user_interrupts(
    raw: Any,
) -> tuple[tuple[dict[str, Any], ...], tuple[str, ...]]:
    """Pull ``ask_user`` questions and interrupt ids from a ``__interrupt__`` payload.

    LangGraph emits ``__interrupt__`` as a tuple of ``Interrupt`` objects (or
    dicts). Each carries a ``value`` with the interrupt payload; soothe's
    ``ask_user`` tool tags it with ``{"type": "ask_user", "questions": [...]}``.

    Returns ``(questions, interrupt_ids)`` — only questions from ``ask_user``
    interrupts are surfaced; other interrupt kinds (tool approval, etc.) yield
    an empty questions tuple but still carry their interrupt id so the CLI can
    render a generic "paused for input" message.
    """
    if not isinstance(raw, (list, tuple)):
        raw = (raw,) if raw is not None else ()
    questions: list[dict[str, Any]] = []
    interrupt_ids: list[str] = []
    for entry in raw:
        value: Any = None
        int_id: str = ""
        # LangGraph Interrupt objects have ``.value`` / ``.id``; serialized
        # dicts use the same keys.
        if hasattr(entry, "value"):
            value = getattr(entry, "value", None)
            int_id = str(getattr(entry, "id", "") or "")
        elif isinstance(entry, dict):
            value = entry.get("value")
            int_id = str(entry.get("id", "") or "")
        if int_id:
            interrupt_ids.append(int_id)
        if isinstance(value, dict) and value.get("type") == "ask_user":
            qs = value.get("questions")
            if isinstance(qs, list):
                for q in qs:
                    if isinstance(q, dict):
                        questions.append(q)
    return tuple(questions), tuple(interrupt_ids)


#: Historical private name — renderers/tests previously reached for it.
_extract_ask_user_interrupts = extract_ask_user_interrupts


def extract_action_requests(raw: Any) -> tuple[dict[str, Any], ...]:
    """Pull renderable approval requests from a ``__interrupt__`` payload.

    A host approval gate suspends the graph with an interrupt value shaped like
    ``{"action_requests": [{"name": ..., "args": ..., "description": ...}],
    "review_configs": [{"action_name": ..., "allowed_decisions": [...]}],
    "escalated_rule_id": ...}``. ``ask_user`` interrupts carry none of it, so
    this stays orthogonal to :func:`extract_ask_user_interrupts`: the
    clarification channel reads ``questions``, while the ACP approval channel
    reads these dicts to render a pending tool call.

    Requests are passed through as dicts (any shape is accepted) and enriched
    with the aligned ``review_configs`` entry's structured fields, which are
    emitted positionally by the host. Whatever name field is available is
    normalized to ``tool``/``name`` so consumers need not guess, and every
    request records the ``interrupt_id`` it was suspended under so a resume
    payload can carry exactly one decision per request to the right interrupt.
    Malformed values yield an empty tuple rather than raising.
    """
    if not isinstance(raw, (list, tuple)):
        raw = (raw,) if raw is not None else ()
    requests: list[dict[str, Any]] = []
    for entry in raw:
        value: Any = None
        interrupt_id: str = ""
        if hasattr(entry, "value"):
            value = getattr(entry, "value", None)
            interrupt_id = str(getattr(entry, "id", "") or "")
        elif isinstance(entry, dict):
            value = entry.get("value")
            interrupt_id = str(entry.get("id", "") or "")
        if not isinstance(value, dict):
            continue
        items = value.get("action_requests")
        configs = value.get("review_configs")
        entries = (
            [item for item in items if isinstance(item, dict)]
            if isinstance(items, (list, tuple))
            else []
        )
        reviews = (
            [cfg for cfg in configs if isinstance(cfg, dict)]
            if isinstance(configs, (list, tuple))
            else []
        )
        for idx in range(max(len(entries), len(reviews))):
            request = dict(entries[idx]) if idx < len(entries) else {}
            if idx < len(reviews):
                for key, cfg_value in reviews[idx].items():
                    request.setdefault(key, cfg_value)
            name = request.get("tool") or request.get("name") or request.get("action_name")
            if isinstance(name, str) and name.strip():
                request.setdefault("tool", name)
                request.setdefault("name", name)
            if interrupt_id:
                request.setdefault("interrupt_id", interrupt_id)
            requests.append(request)
    return tuple(requests)


async def iter_nano_runtime_events(
    agent: Any,
    *,
    run_id: str,
    model: str,
    session: str,
    input_text: str,
    workspace: str | None = None,
    thread_id: str | None = None,
    interaction_mode: str | None = "agent",
    resume_value: Any = None,
) -> AsyncIterator[RuntimeEvent]:
    """Drive ``agent.astream`` and yield sanitized runtime events.

    When ``resume_value`` is set, the run resumes a paused graph (an
    ``ask_user`` interrupt) with that value via ``Command(resume=...)``
    instead of starting a new turn from ``input_text``. When it is not, the
    thread snapshot is probed for a pending ``ask_user`` interrupt — if one is
    found, ``input_text`` *is* the answer and the run resumes with it (the
    CLI's ``fjf`` semantics; the server's ACP path relies on the same rule).
    """
    try:
        from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("langchain-core is required for the nano bridge") from exc

    tid = thread_id or session
    yield RunStarted(run_id=run_id, model=model, session=session)

    # ``None`` lets soothe-nano resolve the mode itself (CLI: the mode was
    # already chosen when the agent was built).
    mode = interaction_mode if interaction_mode in ("agent", "ask") else None
    configurable: dict[str, Any] = {"thread_id": tid}
    if mode:
        configurable["interaction_mode"] = mode
    if workspace:
        configurable["workspace"] = workspace

    # Resume a paused graph (ask_user interrupt) rather than starting a new
    # turn. LangGraph's ``Command(resume=...)`` delivers the value to the
    # ``interrupt()`` call that suspended the graph.
    config = {"configurable": configurable}
    if resume_value is None and str(input_text or "").strip():
        pending = await detect_pending_ask_user(agent, config)
        if pending is not None:
            resume_value = {"answers": [input_text]}
    if resume_value is not None:
        from langgraph.types import Command

        payload: Any = Command(resume=resume_value)
    else:
        payload = {"messages": [HumanMessage(content=input_text)]}
    answer = ""
    composing = False
    open_tools: dict[str, str] = {}
    open_args: dict[str, dict[str, Any]] = {}
    tool_args = ToolCallArgAccumulator()
    emitted_calls: set[str] = set()
    # Per-call clock for in-flight arg refreshes (rate-limited, not once-only)
    # and for the DEBUG wall-clock diagnostics below.
    refreshed_at: dict[str, float] = {}
    started_at: dict[str, float] = {}
    last_step_key = ""
    # Cumulative token accounting across the whole run (summed per generation,
    # deduped by id). Reconciled against authoritative lifecycle totals below.
    usage_acc = TokenUsageAccumulator()
    authoritative_usage: dict[str, int] | None = None
    # Clean input context for the estimation fallback. Streamed AI chunks are
    # cumulative snapshots (or deltas) of the SAME generation, so keeping them
    # all would double-count; the committed ``answer`` is appended as ONE final
    # AI message instead. Tool results are kept as real input context.
    estimate_messages: list[Any] = [HumanMessage(content=input_text)]

    try:
        async for chunk in agent.astream(
            payload,
            config=config,
            stream_mode=["messages", "updates", "custom"],
            subgraphs=True,
        ):
            if not isinstance(chunk, tuple) or len(chunk) != 3:
                continue
            _ns, mode, data = chunk

            # Observe every stream chunk for token usage. ``observe`` is a no-op
            # for non-``messages`` chunks, so this stays cheap and keeps ONE
            # accounting path for all providers.
            usage_acc.observe(chunk)

            if mode == "custom" and isinstance(data, dict):
                # soothe host lifecycle events carry an authoritative cumulative
                # total + optional breakdown; reconcile (last one wins, they are
                # cumulative counters, not deltas).
                turn_usage = _custom_token_usage(data)
                if turn_usage is not None:
                    authoritative_usage = turn_usage
                # Host (soothe) wire tool-call update: pre-parsed args that
                # bypass tool_call_chunks partial-JSON accumulation. Handle
                # before map_custom so it yields a real ToolStarted.
                if str(data.get("type") or "").strip() == _STREAM_TOOL_CALL_UPDATE:
                    for event in _wire_tool_call_update(
                        data,
                        emitted_calls=emitted_calls,
                        refreshed_at=refreshed_at,
                        tool_args=tool_args,
                        started_at=started_at,
                    ):
                        yield event
                    continue
                mapped = map_custom(data)
                if mapped:
                    yield mapped
                continue

            if mode == "updates" and isinstance(data, dict):
                if "__interrupt__" in data:
                    questions, interrupt_ids = extract_ask_user_interrupts(data["__interrupt__"])
                    yield InterruptWaiting(
                        message="Waiting for input…",
                        questions=questions,
                        interrupt_ids=interrupt_ids,
                        action_requests=extract_action_requests(data["__interrupt__"]),
                    )
                    continue
                # Plan steps (todos) and host middleware phases are the only
                # signal soothe gives us about *what* it is doing between tool
                # calls; surface each change once.
                step = update_progress(data)
                if step is not None:
                    key, payload = step
                    if key != last_step_key:
                        last_step_key = key
                        yield Progress(
                            stage="Step",
                            message=StepProgressFormatter.message(payload),
                            raw=payload,
                        )
                continue

            if mode != "messages":
                continue
            if not isinstance(data, tuple) or len(data) != 2:
                continue
            message_obj, _meta = data

            if isinstance(message_obj, AIMessage):
                # Tool args stream as tool_call_chunks (partial JSON); the
                # accumulator resolves them into a dict for both renderers.
                updates = tool_args.ingest_message(message_obj)
                if updates:
                    answer = ""
                    composing = False
                    for tc_id, name, args in updates:
                        if tc_id in emitted_calls:
                            # Later updates refresh args; the call already started.
                            open_args[tc_id] = args
                            # Tool args stream as partial JSON, so ToolStarted
                            # usually carries none — refresh the status line
                            # once they parse (Writing b1.txt, not Writing).
                            # Rate-limited per call: partial JSON grows on
                            # every token, and re-emitting each one would
                            # flood the event stream.
                            if (
                                args
                                and name not in _QUIET_TOOLS
                                and _refresh_due(refreshed_at, tc_id)
                            ):
                                started = started_at.get(tc_id)
                                if started is not None:
                                    logger.debug(
                                        "tool %s in-flight args after %.0f ms",
                                        name,
                                        (time.monotonic() - started) * 1000,
                                    )
                                yield Progress(
                                    stage="Tool",
                                    message=ToolCallSummarizer.summarize(str(name), args),
                                    raw={
                                        "type": "soothe.tool.started",
                                        "tool": name,
                                        "tool_call_id": tc_id,
                                        "args": args,
                                    },
                                )
                            continue
                        emitted_calls.add(tc_id)
                        open_tools[tc_id] = str(name)
                        open_args[tc_id] = args
                        started_at[tc_id] = time.monotonic()
                        yield ToolStarted(tool=str(name), call_id=tc_id, args=args or None)
                    continue
                if getattr(message_obj, "tool_calls", None) or getattr(
                    message_obj, "tool_call_chunks", None
                ):
                    continue
                text = AiTextExtractor.text(message_obj)
                if text:
                    if text.startswith(answer):
                        delta = text[len(answer) :]
                    elif answer.startswith(text):
                        delta = ""
                    else:
                        delta = text
                    if delta:
                        answer = text if text.startswith(answer) else answer + delta
                        if not composing:
                            composing = True
                            yield Progress(stage="Working", message="Composing response…")
                        # Uncommitted: a later tool call discards this text.
                        yield Narration(text=answer)

            elif isinstance(message_obj, ToolMessage):
                # Tool results are genuine input context for later turns; keep
                # them for the estimation fallback (never the cumulative AI
                # chunks, which would double-count).
                estimate_messages.append(message_obj)
                msg_call_id = getattr(message_obj, "tool_call_id", None)
                call = str(msg_call_id) if msg_call_id else None
                tool_name, tc_args = tool_args.pop(msg_call_id)
                if not tc_args:
                    tc_args = open_args.pop(call or "", {}) or {}
                else:
                    open_args.pop(call or "", {})
                resolved_name = (
                    tool_name
                    or open_tools.pop(call or "", "")
                    or getattr(message_obj, "name", None)
                    or "tool"
                )
                status = getattr(message_obj, "status", None)
                err_detail = ToolResultInspector.error_detail(message_obj.content)
                ok = status != "error" and err_detail is None
                detail = ToolResultInspector.simplify_error(err_detail) if err_detail else None
                if str(resolved_name) in _QUIET_TOOLS and ok:
                    # Plan bookkeeping already surfaced as a step event.
                    continue
                started = started_at.pop(call or "", None)
                if started is not None:
                    logger.debug(
                        "tool %s completed after %.0f ms",
                        resolved_name,
                        (time.monotonic() - started) * 1000,
                    )
                yield ToolCompleted(
                    tool=str(resolved_name),
                    ok=ok,
                    call_id=call,
                    args=tc_args or None,
                    detail=detail,
                    preview=detail or ToolResultInspector.preview(message_obj.content),
                )

        if answer:
            # Stream the committed text in word-boundary chunks so protocol
            # projections (ACP, OpenAI SSE) can forward multiple
            # agent_message_chunk / response.output_text.delta events instead
            # of a single monolithic one.
            for text_delta in OutputTextChunker.word_deltas(answer):
                yield text_delta

        # Resolve the final token total: authoritative lifecycle counter wins,
        # then summed provider usage, then the model-aware estimation fallback.
        breakdown = usage_acc.snapshot()
        if authoritative_usage is not None:
            usage = UsageInfo(**authoritative_usage)
        elif breakdown is not None:
            usage = UsageInfo(
                input_tokens=breakdown.input_tokens,
                output_tokens=breakdown.output_tokens,
                total_tokens=breakdown.total_tokens,
                cache_read_tokens=breakdown.cache_read_tokens,
                cache_creation_tokens=breakdown.cache_creation_tokens,
            )
        else:
            conversation = estimate_messages + [AIMessage(content=answer)]
            estimated = usage_acc.estimate(conversation, model=model)
            usage = UsageInfo(
                input_tokens=estimated.input_tokens,
                output_tokens=estimated.output_tokens,
                total_tokens=estimated.total_tokens,
            )
        yield RunCompleted(output_text=answer, usage=usage)
    except Exception as exc:  # noqa: BLE001
        # Preserve the original type and stack so the CLI can report the real
        # cause (the event is re-wrapped downstream, which would otherwise
        # destroy both).
        yield RunFailed(
            message=str(exc) or type(exc).__name__,
            exc_type=type(exc).__name__,
            traceback="".join(_traceback.format_exception(type(exc), exc, exc.__traceback__)),
        )
