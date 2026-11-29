"""Guarda de bucles: la misma llamada a tool repetida sin escribir nada recibe una pregunta
y, si el modelo la ignora, la fase se corta (run reanudable)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import AsyncGenerator

import pytest

pytest.importorskip("google.adk")

from google.adk.models.base_llm import BaseLlm  # noqa: E402
from google.adk.models.llm_request import LlmRequest  # noqa: E402
from google.adk.models.llm_response import LlmResponse  # noqa: E402
from google.genai import types  # noqa: E402

from factory_app import agents, loop_guard  # noqa: E402
from factory_app.loop_guard import ASK_AT, STOP_AT, RepeatedToolCalls  # noqa: E402
from factory_app.orchestrator import ADKExecutor  # noqa: E402
from tests.factory.conftest import activate_project  # noqa: E402
from tests.factory.test_adk_executor import STEP  # noqa: E402

READ = SimpleNamespace(name="read_repo_file")
WRITE = SimpleNamespace(name="write_product_file")
CTX = SimpleNamespace(state={}, agent_name="CoderAgent")
ARGS = {"relative_path": "js/app.js"}


def _calls(n, args=ARGS):
    return [loop_guard.before_tool(READ, args, CTX) for _ in range(n)]


def test_thresholds_are_neither_tiny_nor_huge():
    assert 6 <= ASK_AT < STOP_AT <= 2 * ASK_AT


def test_repeated_reads_get_a_question_instead_of_running():
    with loop_guard.phase():
        assert _calls(ASK_AT - 1) == [None] * (ASK_AT - 1)  # releer es normal
        answer = loop_guard.before_tool(READ, ARGS, CTX)
    assert answer["ok"] is False and "no se ejecuto" in answer["question"]
    assert f"{ASK_AT} llamadas identicas" in answer["question"]
    assert "read_repo_file(js/app.js)" in answer["question"]


def test_ignoring_the_question_stops_the_phase():
    with loop_guard.phase():
        _calls(STOP_AT - 1)
        with pytest.raises(RepeatedToolCalls, match="cambia el modelo"):
            loop_guard.before_tool(READ, ARGS, CTX)


def test_a_successful_write_is_progress_and_resets_the_count():
    with loop_guard.phase():
        _calls(ASK_AT - 1)
        loop_guard.after_tool(WRITE, {}, CTX, {"ok": False, "error": "x"})  # fallida: no
        assert loop_guard.before_tool(READ, ARGS, CTX) is not None
        loop_guard.after_tool(WRITE, {}, CTX, {"ok": True})
        assert _calls(ASK_AT - 1) == [None] * (ASK_AT - 1)


def test_different_calls_are_counted_apart_and_writes_never_blocked():
    with loop_guard.phase():
        _calls(ASK_AT - 1)
        assert _calls(ASK_AT - 1, {"relative_path": "js/words.js"}) == [None] * (ASK_AT - 1)
        assert all(loop_guard.before_tool(WRITE, ARGS, CTX) is None for _ in range(STOP_AT))


def test_no_guard_outside_a_phase():
    assert _calls(STOP_AT + 1) == [None] * (STOP_AT + 1)


class LoopingLlm(BaseLlm):
    """Pide siempre la misma tool. `obey`: al recibir la pregunta, termina su reporte."""

    model: str = "fake"
    obey: bool = True
    calls: int = 0

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        last = [p.function_response for c in llm_request.contents for p in (c.parts or [])
                if p.function_response]
        asked = bool(last) and "question" in (last[-1].response or {})
        if asked and self.obey:
            parts = [types.Part(text=f"# Plan\n{STEP}\nRECOMMENDATION: PROCEED")]
        else:
            self.calls += 1
            call = types.FunctionCall(name="list_repo_files", args={"prefix": "docs"})
            parts = [types.Part(function_call=call)]
        yield LlmResponse(content=types.Content(role="model", parts=parts))


@pytest.fixture()
def looping(monkeypatch, tmp_path):
    llm = LoopingLlm()
    real = agents._agent

    def with_fake(*args, **kwargs):
        agent = real(*args, **kwargs)
        agent.model = llm
        return agent

    monkeypatch.setattr(agents, "_agent", with_fake)
    activate_project(tmp_path, monkeypatch)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "SPEC.md").write_text("# Spec\n", encoding="utf-8")
    return llm, tmp_path


def _events(tmp, kind):
    path = tmp / "runs" / "CR-001" / "activity.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    return [e for e in map(json.loads, lines) if e["kind"] == kind]


def test_a_model_that_answers_the_question_finishes_the_phase(looping):
    llm, tmp = looping
    (tmp / "runs" / "CR-001").mkdir(parents=True)
    out = ADKExecutor().run_agent("plan", {"change_id": "CR-001", "cr_text": "CR"})
    assert out["recommendation"] == "PROCEED"
    assert llm.calls == ASK_AT  # la llamada ASK_AT recibio la pregunta, no se ejecuto
    assert [e["repeats"] for e in _events(tmp, "tool_loop_question")] == [ASK_AT]
    audit = (tmp / "runs" / "CR-001" / "tool-calls.jsonl").read_text(encoding="utf-8")
    assert audit.count('"ok": true') == ASK_AT - 1


def test_a_model_that_keeps_looping_stops_the_phase(looping):
    llm, tmp = looping
    llm.obey = False
    (tmp / "runs" / "CR-001").mkdir(parents=True)
    with pytest.raises(RepeatedToolCalls, match="en bucle"):
        ADKExecutor().run_agent("plan", {"change_id": "CR-001", "cr_text": "CR"})
    assert llm.calls == STOP_AT
    assert [e["repeats"] for e in _events(tmp, "tool_loop_stop")] == [STOP_AT]
