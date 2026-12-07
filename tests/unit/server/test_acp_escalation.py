"""Approval escalation event plumbing (IG-004 Task 3).

A host approval gate suspends the graph with an ``action_requests`` interrupt;
``InterruptWaiting`` must carry those dicts so the ACP surface can render a
pending tool_call for ``session/request_permission``. The ``ask_user``
clarification channel (questions / interrupt ids) stays unchanged.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from langgraph.types import Interrupt

from flowjet.core.bridges.nano.backend import NanoRuntimeBackend
from flowjet.core.bridges.nano.mapping import extract_action_requests
from flowjet.core.events import InterruptWaiting, RunRequest

_QUESTIONS = [
    {
        "question": "Which auth method should I use?",
        "header": "Auth method",
        "options": [{"label": "API Key", "description": "Use an API key"}],
    }
]

_ESCALATED = {
    "action_requests": [
        {
            "name": "write_file",
            "args": {"file_path": "a.py", "content": "x"},
            "description": "Approval required\n\nTool: write_file",
        }
    ],
    "review_configs": [{"action_name": "write_file", "allowed_decisions": ["approve", "reject"]}],
    "escalated_rule_id": "rule-7",
}


class FakeAgent:
    """Stub agent yielding a pre-canned astream chunk sequence."""

    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = chunks

    async def astream(self, *_a: Any, **_k: Any) -> AsyncIterator[Any]:
        for chunk in self._chunks:
            yield chunk


def _interrupt_chunk(value: Any, *, as_dict: bool = False) -> Any:
    entry: Any = {"value": value, "id": "int-1"} if as_dict else Interrupt(value=value, id="int-1")
    return ((), "updates", {"__interrupt__": (entry,)})


async def _events(*chunks: Any) -> list[Any]:
    backend = NanoRuntimeBackend(agent=FakeAgent(list(chunks)))
    request = RunRequest(model="default", input_text="hi", session="ses_1")
    return [event async for event in backend.stream_run(request)]


def _waiting(events: list[Any]) -> InterruptWaiting:
    waiting = [event for event in events if isinstance(event, InterruptWaiting)]
    assert len(waiting) == 1
    return waiting[0]


# ---------------------------------------------------------------------------
# InterruptWaiting field + extract_action_requests
# ---------------------------------------------------------------------------


def test_interrupt_waiting_defaults_to_empty_action_requests() -> None:
    event = InterruptWaiting(message="Waiting for input…")
    assert event.action_requests == ()
    assert event.questions == ()
    assert event.interrupt_ids == ()


def test_extract_action_requests_merges_review_configs() -> None:
    requests = extract_action_requests((Interrupt(value=_ESCALATED, id="int-1"),))
    assert len(requests) == 1
    assert requests[0]["tool"] == "write_file"
    assert requests[0]["name"] == "write_file"
    assert requests[0]["args"] == {"file_path": "a.py", "content": "x"}
    assert requests[0]["description"].startswith("Approval required")
    assert requests[0]["allowed_decisions"] == ["approve", "reject"]


def test_extract_action_requests_from_serialized_dicts() -> None:
    value = {
        "action_requests": [{"tool": "bash", "args": {"command": "ls"}, "description": "run"}],
        "review_configs": [{"action_name": "bash", "allowed_decisions": ["approve"]}],
    }
    assert extract_action_requests({"value": value, "id": "int-2"})[0]["tool"] == "bash"


def test_extract_action_requests_from_review_configs_only() -> None:
    raw = (
        Interrupt(
            value={"review_configs": [{"action_name": "bash", "allowed_decisions": ["approve"]}]},
            id="int-1",
        ),
    )
    requests = extract_action_requests(raw)
    assert len(requests) == 1
    assert requests[0]["tool"] == "bash"
    assert requests[0]["allowed_decisions"] == ["approve"]


@pytest.mark.parametrize(
    "raw",
    [
        None,
        (),
        True,
        (Interrupt(value=None, id="int-1"),),
        (Interrupt(value="oops", id="int-1"),),
        ({"value": {"action_requests": "oops", "review_configs": None}, "id": "int-1"},),
        ([1, None, "x"],),
    ],
)
def test_extract_action_requests_tolerates_malformed(raw: Any) -> None:
    assert extract_action_requests(raw) == ()


def test_extract_action_requests_skips_non_dict_entries() -> None:
    raw = (
        Interrupt(
            value={
                "action_requests": ["bad", 42, {"tool": "bash"}],
                "review_configs": [None, "bad"],
            },
            id="int-1",
        ),
    )
    # Every request records the interrupt it was suspended under so the resume
    # payload can carry exactly one decision per request to the right interrupt.
    assert extract_action_requests(raw) == (
        {"tool": "bash", "name": "bash", "interrupt_id": "int-1"},
    )


def test_extract_action_requests_multiple_interrupts() -> None:
    raw = (
        Interrupt(value={"action_requests": [{"tool": "a"}]}, id="int-1"),
        {"value": {"action_requests": [{"tool": "b"}]}, "id": "int-2"},
    )
    requests = extract_action_requests(raw)
    assert [r["tool"] for r in requests] == ["a", "b"]
    assert [r["interrupt_id"] for r in requests] == ["int-1", "int-2"]


# ---------------------------------------------------------------------------
# __interrupt__ branch of iter_nano_runtime_events
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ask_user_interrupt_has_no_action_requests() -> None:
    events = await _events(_interrupt_chunk({"type": "ask_user", "questions": _QUESTIONS}))
    waiting = _waiting(events)
    assert waiting.questions == tuple(_QUESTIONS)
    assert waiting.interrupt_ids == ("int-1",)
    assert waiting.action_requests == ()


@pytest.mark.asyncio
async def test_approval_escalation_propagates_action_requests() -> None:
    events = await _events(_interrupt_chunk(_ESCALATED))
    waiting = _waiting(events)
    assert waiting.questions == ()
    assert waiting.interrupt_ids == ("int-1",)
    assert len(waiting.action_requests) == 1
    request = waiting.action_requests[0]
    assert request["tool"] == "write_file"
    assert request["args"] == {"file_path": "a.py", "content": "x"}
    assert request["description"]
    assert request["allowed_decisions"] == ["approve", "reject"]


@pytest.mark.asyncio
async def test_approval_escalation_from_serialized_interrupts() -> None:
    value = {
        "action_requests": [{"tool": "bash", "args": {"command": "ls"}}],
        "review_configs": [{"action_name": "bash"}],
        "escalated_rule_id": "rule-7",
    }
    events = await _events(_interrupt_chunk(value, as_dict=True))
    waiting = _waiting(events)
    assert waiting.interrupt_ids == ("int-1",)
    assert waiting.action_requests[0]["tool"] == "bash"
    assert waiting.action_requests[0]["args"] == {"command": "ls"}


@pytest.mark.asyncio
async def test_missing_action_requests_yields_empty_tuple() -> None:
    events = await _events(_interrupt_chunk({"escalated_rule_id": "rule-7"}))
    waiting = _waiting(events)
    assert waiting.interrupt_ids == ("int-1",)
    assert waiting.action_requests == ()
    assert waiting.message == "Waiting for input…"


@pytest.mark.asyncio
async def test_malformed_interrupt_value_is_tolerated() -> None:
    events = await _events(
        _interrupt_chunk({"action_requests": "oops", "review_configs": [None]}),
        ((), "updates", {"__interrupt__": True}),
        _interrupt_chunk([1, None], as_dict=True),
    )
    waiting = [event for event in events if isinstance(event, InterruptWaiting)]
    assert len(waiting) == 3
    assert all(event.action_requests == () for event in waiting)
    assert [event.interrupt_ids for event in waiting] == [("int-1",), (), ("int-1",)]
