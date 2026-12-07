"""Agent Runtime Protocol event types (RFC-001 §8)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class RunStarted:
    run_id: str
    model: str
    session: str | None = None


@dataclass(frozen=True, slots=True)
class Progress:
    stage: str
    message: str
    # Raw soothe-nano custom payload. Renderers that speak nano natively (the
    # terminal) use it to derive a label/colour; protocol projections (SSE/ACP)
    # use ``stage``/``message`` and ignore it. Carrying it keeps ONE mapper
    # lossless for both surfaces.
    raw: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class ToolStarted:
    tool: str
    call_id: str | None = None
    args: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class ToolCompleted:
    tool: str
    ok: bool
    call_id: str | None = None
    duration_ms: int | None = None
    args: dict[str, Any] | None = None
    detail: str | None = None
    preview: str | None = None


@dataclass(frozen=True, slots=True)
class Narration:
    """Uncommitted answer text (may still be discarded).

    The agent narrates between tool calls ("Let me look that up."). That text is
    superseded as soon as a tool call starts, so it must never reach a protocol
    client — but the terminal wants it for its live progress preview. Renderers
    that speak a wire protocol ignore this event and consume ``OutputTextDelta``
    (emitted once the text is committed) instead.
    """

    text: str


@dataclass(frozen=True, slots=True)
class OutputTextDelta:
    delta: str


@dataclass(frozen=True, slots=True)
class InterruptWaiting:
    """Agent paused for human input (``ask_user`` interrupt).

    When the pause comes from soothe's ``ask_user`` tool, ``questions`` carries
    the structured question specs the model asked, so the CLI can render them
    and accept an answer that resumes the run on a follow-up invocation.

    A pause without questions (an approval escalation) carries the host's
    ``action_requests`` so protocol surfaces can render a pending tool call
    before asking for a decision.
    """

    message: str | None = None
    questions: tuple[dict[str, Any], ...] = ()
    interrupt_ids: tuple[str, ...] = ()
    action_requests: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class UsageInfo:
    """Token consumption for one run.

    ``cache_*`` are a *subset* of ``input_tokens`` (never added to
    ``total_tokens`` a second time); they are carried for clients that render a
    cache-aware breakdown. ``total_tokens`` is the authoritative cumulative
    consumption shown in the CLI footer.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0


@dataclass(frozen=True, slots=True)
class RunCompleted:
    output_text: str
    usage: UsageInfo | None = None


@dataclass(frozen=True, slots=True)
class RunFailed:
    message: str
    code: str | None = None
    # Original exception type name + pre-rendered traceback, so renderers can
    # report the real cause instead of a re-wrapped RuntimeError.
    exc_type: str | None = None
    traceback: str | None = None


@dataclass(frozen=True, slots=True)
class RunRequest:
    model: str
    input_text: str
    session: str | None = None
    metadata: dict[str, Any] | None = None
    run_id: str | None = None
    # When set, the run resumes a paused graph (``ask_user`` interrupt) with the
    # given value instead of starting a new turn from ``input_text``. The value
    # is passed to LangGraph's ``Command(resume=...)``.
    resume_value: Any = None
    # Normalized image attachments (``{"mime_type": ..., "data": <base64>}``)
    # extracted from the wire input. The backend lands them in the turn
    # workspace's engine-local cache (`.soothe/cache/attachments/`, IG-CORE-012)
    # before the agent runs so vision tools can address them.
    attachments: tuple[dict[str, str], ...] | None = None


@dataclass(frozen=True, slots=True)
class ModelInfo:
    id: str
    owned_by: str = "flowjet"


RuntimeEvent = (
    RunStarted
    | Progress
    | Narration
    | ToolStarted
    | ToolCompleted
    | OutputTextDelta
    | InterruptWaiting
    | RunCompleted
    | RunFailed
)
