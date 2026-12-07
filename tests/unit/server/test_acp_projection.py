"""Unit tests for RFC-006 §7 projection, stop reasons and approval."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass

import pytest
from acp.exceptions import RequestError
from acp.schema import RequestPermissionResponse

from flowjet.core.events import (
    InterruptWaiting,
    ModelInfo,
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
from flowjet.core.sessions import InMemorySessionStore
from flowjet.server.acp.agent import FlowJetAcpAgent
from flowjet.server.acp.session import SessionRegistry


@dataclass
class _TextBlock:
    text: str


class _Scripted:
    def __init__(self, *runs: list[RuntimeEvent]) -> None:
        self._runs = list(runs) or [[]]
        self.requests: list[RunRequest] = []
        self.deleted: list[str] = []

    async def list_models(self) -> list[ModelInfo]:
        return [ModelInfo(id="default")]

    async def delete_run(self, run_id: str) -> None:
        self.deleted.append(run_id)

    async def stream_run(self, request: RunRequest) -> AsyncIterator[RuntimeEvent]:
        self.requests.append(request)
        events = self._runs.pop(0) if self._runs else []
        for event in events:
            yield event


class _Client:
    def __init__(
        self, *, outcome: dict | None = None, permission_error: Exception | None = None
    ) -> None:
        self.updates: list[tuple[str, object]] = []
        self.permissions: list[dict] = []
        self.elicitations: list[dict] = []
        self._outcome = outcome or {"outcome": "selected", "optionId": "approve"}
        self._permission_error = permission_error

    async def session_update(self, session_id: str, update, **kwargs) -> None:  # type: ignore[no-untyped-def]
        self.updates.append((session_id, update))

    async def request_permission(self, session_id, tool_call, options, **kwargs):  # type: ignore[no-untyped-def]
        self.permissions.append(
            {"session_id": session_id, "tool_call": tool_call, "options": options}
        )
        if self._permission_error is not None:
            raise self._permission_error
        return RequestPermissionResponse(outcome=self._outcome)

    async def create_elicitation(self, message, mode, **kwargs):  # type: ignore[no-untyped-def]
        self.elicitations.append({"message": message, "mode": mode})
        return None

    @property
    def kinds(self) -> list[str]:
        return [str(getattr(update, "session_update", None)) for _, update in self.updates]

    def of(self, kind: str) -> list[object]:
        return [
            update for _, update in self.updates if getattr(update, "session_update", None) == kind
        ]


async def _prompt(
    backend: _Scripted,
    client: _Client,
    *,
    prompt: list | None = None,
    capabilities: object | None = None,
    timeout: float = 300.0,
):
    agent = FlowJetAcpAgent(
        backend=backend,
        client=client,
        registry=SessionRegistry(),
        store=InMemorySessionStore(),
        approval_timeout=timeout,
    )
    sid = (await agent.new_session(cwd="/work")).session_id
    response = await agent.prompt(sid, prompt or [_TextBlock("hello")])
    return response, sid


@pytest.mark.asyncio
async def test_prompt_emits_all_available_variants_with_shared_message_id():
    backend = _Scripted(
        [
            RunStarted(run_id="r1", model="default"),
            Progress(
                stage="Working",
                message="Thinking…",
                raw={"type": "soothe.step.progress", "steps": 2, "step": 1},
            ),
            Narration(text="looking"),
            ToolStarted(tool="read_file", call_id="c1", args={"path": "/a"}),
            ToolCompleted(tool="read_file", ok=True, call_id="c1"),
            OutputTextDelta(delta="answer"),
            RunCompleted(
                output_text="answer",
                usage=UsageInfo(total_tokens=9, input_tokens=4, output_tokens=5),
            ),
        ]
    )
    client = _Client()
    response, sid = await _prompt(backend, client)
    for kind in (
        "available_commands_update",
        "user_message_chunk",
        "session_info_update",
        "agent_thought_chunk",
        "plan",
        "tool_call",
        "tool_call_update",
        "agent_message_chunk",
    ):
        assert kind in client.kinds, f"missing {kind}"
    assert "usage_update" not in client.kinds  # no context-window data source
    chunks = (
        client.of("agent_message_chunk")
        + client.of("agent_thought_chunk")
        + client.of("user_message_chunk")
    )
    assert {getattr(chunk, "message_id", None) for chunk in chunks} == {
        client.of("user_message_chunk")[0].message_id
    }
    assert response.stop_reason == "end_turn"
    assert response.usage.total_tokens == 9
    assert backend.requests[0].metadata["interaction_mode"] == "agent"


@pytest.mark.asyncio
async def test_final_text_is_emitted_when_backend_does_not_stream():
    client = _Client()
    response, _ = await _prompt(_Scripted([RunCompleted(output_text="final")]), client)
    assert "final" in [chunk.content.text for chunk in client.of("agent_message_chunk")]
    assert response.stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_run_failure_and_cancellation_stop_reasons():
    client = _Client()
    response, _ = await _prompt(_Scripted([RunFailed(message="boom", code="cancelled")]), client)
    assert response.stop_reason == "cancelled"
    client2 = _Client()
    response2, _ = await _prompt(_Scripted([RunFailed(message="boom")]), client2)
    assert response2.stop_reason == "end_turn"
    assert any("boom" in c.content.text for c in client2.of("agent_message_chunk"))


@pytest.mark.asyncio
async def test_approval_escalation_resumes_the_same_turn():
    escalation = InterruptWaiting(
        message="Approval required",
        interrupt_ids=("i1",),
        action_requests=({"tool": "write_file", "args": {"path": "/x"}},),
    )
    backend = _Scripted([escalation], [RunCompleted(output_text="done")])
    client = _Client()
    response, sid = await _prompt(backend, client)
    assert len(client.permissions) == 1
    assert client.permissions[0]["tool_call"].tool_call_id
    assert [opt.kind for opt in client.permissions[0]["options"]][0] == "allow_once"
    assert backend.requests[1].resume_value == {"decisions": [{"type": "approve"}]}
    assert backend.requests[1].run_id != backend.requests[0].run_id
    assert any(getattr(u, "status", None) == "pending" for u in client.of("tool_call"))
    assert any(getattr(u, "status", None) == "completed" for u in client.of("tool_call_update"))
    assert response.stop_reason == "end_turn"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", [{"outcome": "cancelled"}, {"outcome": "selected", "optionId": "reject"}]
)
async def test_denied_approval_fails_closed_and_refuses(outcome: dict):
    escalation = InterruptWaiting(interrupt_ids=("i1",), action_requests=({"tool": "write_file"},))
    backend = _Scripted([escalation], [])
    client = _Client(outcome=outcome)
    response, _ = await _prompt(backend, client)
    assert backend.requests[1].resume_value == {"decisions": [{"type": "reject"}]}
    assert response.stop_reason == "refusal"


@pytest.mark.asyncio
async def test_permission_timeout_is_a_rejection():
    escalation = InterruptWaiting(interrupt_ids=("i1",), action_requests=({"tool": "write_file"},))
    backend = _Scripted([escalation], [])
    client = _Client(permission_error=TimeoutError())
    response, _ = await _prompt(backend, client, timeout=0.01)
    assert backend.requests[1].resume_value == {"decisions": [{"type": "reject"}]}
    assert response.stop_reason == "refusal"


@pytest.mark.asyncio
async def test_clarification_uses_elicitation_when_advertised_and_falls_back():
    questions = (
        {"question": "Which?", "header": "Q", "options": [{"label": "A", "description": ""}]},
    )
    event = InterruptWaiting(message="Waiting", questions=questions, interrupt_ids=("i1",))
    client = _Client()
    agent = FlowJetAcpAgent(
        backend=_Scripted([event]),
        client=client,
        registry=SessionRegistry(),
        store=InMemorySessionStore(),
    )
    sid = (await agent.new_session(cwd="/work")).session_id
    await agent.prompt(sid, [_TextBlock("hello")])
    assert client.elicitations == []  # no capability advertised
    assert "agent_message_chunk" in client.kinds

    from acp.schema import ClientCapabilities, ElicitationCapabilities

    client2 = _Client()
    agent2 = FlowJetAcpAgent(
        backend=_Scripted([event]),
        client=client2,
        registry=SessionRegistry(),
        store=InMemorySessionStore(),
    )
    await agent2.initialize(1, ClientCapabilities(elicitation=ElicitationCapabilities(form={})))
    sid2 = (await agent2.new_session(cwd="/work")).session_id
    await agent2.prompt(sid2, [_TextBlock("hello")])
    assert len(client2.elicitations) == 1
    assert "agent_message_chunk" in client2.kinds


@pytest.mark.asyncio
async def test_prompt_content_flattening_and_audio_rejection():
    from acp.helpers import embedded_text_resource, resource_block

    client = _Client()
    backend = _Scripted([RunCompleted(output_text="ok")])
    response, _ = await _prompt(
        backend,
        client,
        prompt=[
            _TextBlock("hello"),
            resource_block(embedded_text_resource("flowjet://r", "extra")),
        ],
    )
    assert backend.requests[0].input_text == "hello\nextra"
    assert response.stop_reason == "end_turn"

    agent = FlowJetAcpAgent(
        backend=_Scripted([]),
        client=_Client(),
        registry=SessionRegistry(),
        store=InMemorySessionStore(),
    )
    sid = (await agent.new_session(cwd="/work")).session_id
    with pytest.raises(RequestError) as exc:
        await agent.prompt(sid, [type("Audio", (), {"type": "audio", "data": "x"})()])
    assert exc.value.code == -32602
