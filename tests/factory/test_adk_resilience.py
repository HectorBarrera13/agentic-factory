"""Modo --adk sin API: parseo de la recomendacion, placeholders de instrucciones,
reintentos transitorios, truncado visible y contexto del Coder Fix / Test Analyst."""

from __future__ import annotations

import re

import pytest

from factory_app import orchestrator as ORCH
from factory_app.orchestrator import ADKExecutor, AwaitingHuman, Blocked, FakeExecutor
from tests.factory.test_orchestrator import (
    approve,
    decide,
    drive,
    sandbox,  # noqa: F401  (fixture)
    state,
)


# ---------------------------------------------------------------- RECOMMENDATION
@pytest.mark.parametrize(
    ("report", "expected"),
    [
        ("PROCEED, no HUMAN_CLARIFICATION_REQUIRED\nRECOMMENDATION: PROCEED", "PROCEED"),
        ("Stop conditions: STOP if unclear.\nRECOMMENDATION: PROCEED\n", "PROCEED"),
        ("**RECOMMENDATION:** HUMAN_CLARIFICATION_REQUIRED", "HUMAN_CLARIFICATION_REQUIRED"),
        ("RECOMMENDATION: PROCEED\n...\nRECOMMENDATION: HUMAN_CLARIFICATION_REQUIRED",
         "HUMAN_CLARIFICATION_REQUIRED"),  # la ultima manda
        ("STOP: falta politica, HUMAN_CLARIFICATION_REQUIRED", "MISSING"),
        ("   \n", "EMPTY"),
    ],
)
def test_recommendation_is_read_only_from_its_line(report, expected):
    assert ORCH.parse_recommendation(report) == expected


class Answers(FakeExecutor):
    def __init__(self, **by_phase):
        super().__init__()
        self.by_phase = by_phase

    def run_agent(self, phase, context):
        if phase in self.by_phase:
            return {"report": "# x\n", "recommendation": self.by_phase.pop(phase)}
        return super().run_agent(phase, context)


class AlwaysBroken(FakeExecutor):
    """El modelo nunca cumple el contrato en `phase` (las demas fases van bien)."""

    def __init__(self, phase, reco="MISSING"):
        super().__init__()
        self.phase, self.reco, self.contexts = phase, reco, []

    def run_agent(self, phase, context):
        if phase == self.phase:
            self.contexts.append(context)
            return {"report": "# x\n", "recommendation": self.reco}
        return super().run_agent(phase, context)


def _events(run, kind):
    import json

    path = run / "activity.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    return [e for e in map(json.loads, lines) if e["kind"] == kind]


@pytest.mark.parametrize("reco", ["MISSING", "EMPTY", "NO_CONTENT"])
def test_an_invalid_intake_answer_is_retried_without_charging_the_po(sandbox, reco):  # noqa: F811
    run = sandbox()
    with pytest.raises(AwaitingHuman) as exc:
        ORCH.advance("CR-T", Answers(intake=reco))  # 1a respuesta rota, la 2a valida
    assert exc.value.gate == "requirements"
    st = state(run)
    assert st["status"] == "REQUIREMENTS_GATE"  # gate normal de requisitos, no un escalado
    assert not st.get("po_clarifications") and not st.get("stop_reason")
    assert [e["n"] for e in _events(run, "answer_retry")] == [1]


def test_a_persistently_invalid_intake_blocks_without_gate_nor_clarification(sandbox):  # noqa: F811
    run = sandbox()
    ex = AlwaysBroken("intake")
    with pytest.raises(Blocked):
        ORCH.advance("CR-T", ex)
    st = state(run)
    assert st["status"] == "INTAKE_PENDING"  # reanudable en su fase; nunca PROCEED
    assert st["blocked"]["cause"] == "model_contract" and st["blocked"]["phase"] == "intake"
    assert not st.get("awaiting_gate") and not st.get("po_clarifications")
    assert len(ex.contexts) == ORCH.CONTRACT_RETRIES + 1
    assert "contract_reminder" not in ex.contexts[0]
    assert all("RECOMMENDATION: PROCEED" in c["contract_reminder"] for c in ex.contexts[1:])
    assert not (run / "03-implementation-plan.md").exists()
    # Avanzar repite la fase; con un modelo que responde bien sigue el flujo normal
    with pytest.raises(AwaitingHuman) as exc:
        ORCH.advance("CR-T", FakeExecutor())
    assert exc.value.gate == "requirements"
    assert "blocked" not in state(run)


def test_a_persistently_invalid_plan_blocks_before_the_plan_gate(sandbox):  # noqa: F811
    run = sandbox()
    drive(run, FakeExecutor(), stop_at="plan")  # requisitos aprobados, plan listo
    (run / "factory-state.json").write_text(
        (run / "factory-state.json").read_text(encoding="utf-8").replace(
            '"planned": true', '"planned": false'), encoding="utf-8")
    with pytest.raises(Blocked):
        ORCH.advance("CR-T", AlwaysBroken("plan", "NO_CONTENT"))
    st = state(run)
    assert st["status"] == "PLAN_PENDING" and st["blocked"]["cause"] == "model_contract"
    assert not st.get("po_clarifications") and st["human_gates"]["plan"] == "PENDING"
    assert not (run / "05-coder-report.md").exists()


def test_a_real_clarification_request_is_not_retried(sandbox):  # noqa: F811
    run = sandbox()
    with pytest.raises(AwaitingHuman):
        ORCH.advance("CR-T", Answers(intake="HUMAN_CLARIFICATION_REQUIRED"))
    st = state(run)
    assert st["status"] == "ESCALATED" and st["awaiting_gate"] == "requirements"
    assert not _events(run, "answer_retry")


# ---------------------------------------------------------------- reportes sin contenido
PLAN = (
    "| Task | AC | files | tests |\n|---|---|---|---|\n"
    "| T1 sala | AC-01 | js/sync.js | tests/sync.test.mjs |\n"
)


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        ("RECOMMENDATION: PROCEED", "NO_CONTENT"),
        ("# Plan\n\nRECOMMENDATION: PROCEED\n", "NO_CONTENT"),
        (PLAN + "\nRECOMMENDATION: PROCEED", "PROCEED"),
        # pedir aclaracion no necesita un reporte largo
        ("RECOMMENDATION: HUMAN_CLARIFICATION_REQUIRED", "HUMAN_CLARIFICATION_REQUIRED"),
        ("", "EMPTY"),
    ],
)
def test_a_proceed_without_content_is_not_a_report(report, expected):
    assert ORCH.judge_report(report) == expected


def test_the_report_is_rebuilt_from_the_whole_phase_when_the_final_message_is_bare():
    final = "RECOMMENDATION: PROCEED"
    assert ORCH.assemble_report(final, [PLAN, final]) == PLAN + "\n\n" + final
    full = PLAN + "\nRECOMMENDATION: PROCEED"
    assert ORCH.assemble_report(full, ["leyendo...", full]) == full  # el final ya basta
    assert ORCH.assemble_report(final, [final]) == final  # no hay nada mas que recuperar


def test_intake_and_planner_prompts_demand_the_recommendation_line():
    from factory_app import prompts

    for text in (prompts.INTAKE_INSTRUCTION, prompts.PLANNER_INSTRUCTION):
        assert "RECOMMENDATION: PROCEED" in text
        assert "RECOMMENDATION: HUMAN_CLARIFICATION_REQUIRED" in text


# ---------------------------------------------------------------- placeholders ADK
def test_instruction_placeholders_are_optional_in_fresh_sessions():
    """Cada fase corre en una sesion ADK NUEVA (estado vacio): un `{var}` obligatorio
    lanza KeyError 'Context variable not found'. Todos deben ser `{var?}`."""
    pytest.importorskip("google.adk")
    from factory_app import agents

    for name in dir(agents):
        agent = getattr(agents, name)
        instruction = getattr(agent, "instruction", None)
        if not isinstance(instruction, str):
            continue
        for var in re.findall(r"\{([A-Za-z_][\w.]*\??)\}", instruction):
            assert var.endswith("?"), f"{name}: placeholder obligatorio {{{var}}}"


# ---------------------------------------------------------------- reintentos
@pytest.mark.parametrize(
    "msg", ["RESOURCE_EXHAUSTED: quota", "UNAVAILABLE", "429 Too Many", "model under high demand"]
)
def test_transient_errors_are_detected(msg):
    assert ORCH._is_transient(Exception(msg))


def test_non_transient_error_is_not_retried():
    assert not ORCH._is_transient(ValueError("Context variable not found"))


def test_successful_retries_are_recorded_in_state(sandbox, monkeypatch):  # noqa: F811
    import time

    run = sandbox()
    monkeypatch.setattr(time, "sleep", lambda s: None)
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("503 UNAVAILABLE")
        return "ok"

    assert ADKExecutor(backoff_base=0)._call_with_backoff(flaky, "intake", "CR-T") == "ok"
    st = state(run)
    assert st["llm_retries"] == 2 and "EXHAUSTED" not in st["last_llm_note"]


def test_phase_retries_are_visible_in_the_activity(sandbox, monkeypatch):  # noqa: F811
    """Sin esto la fase parecia colgada mientras el backoff esperaba."""
    import time

    from factory_app import activity

    run = sandbox()
    monkeypatch.setattr(time, "sleep", lambda s: None)
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("503 UNAVAILABLE")
        return "ok"

    with activity.track(run):
        ADKExecutor(backoff_base=0)._call_with_backoff(flaky, "intake", "CR-T")
    retries = _events(run, "llm_retry")
    assert [(e["phase"], e["scope"], e["n"]) for e in retries] == [
        ("intake", "phase", 1), ("intake", "phase", 2)]
    assert "503" in retries[0]["error"]


def test_exhausted_retries_degrade_the_stored_probe(sandbox, monkeypatch):  # noqa: F811
    import time

    from factory_app import probe

    run = sandbox()
    monkeypatch.setattr(time, "sleep", lambda s: None)
    probe._store("gemini", "g-z", {"status": "OK", "at": time.time()})

    def always_429():
        raise RuntimeError("429 RESOURCE_EXHAUSTED")

    ex = ADKExecutor(backoff_base=0, max_retries=1)
    with pytest.raises(ORCH.TransientModelError):
        ex._call_with_backoff(always_429, "intake", "CR-T", model=("gemini", "g-z"))
    assert probe.result("gemini", "g-z")["status"] == "QUOTA"
    assert "EXHAUSTED" in state(run)["last_llm_note"]
    # al reanudar, la fase sale bien a la primera: la nota vieja ya no describe el run
    assert ex._call_with_backoff(lambda: "ok", "intake", "CR-T") == "ok"
    assert "EXHAUSTED" not in state(run)["last_llm_note"]


def test_request_retries_count_in_the_metric(sandbox):  # noqa: F811
    run = sandbox()
    ex = ADKExecutor(backoff_base=0, max_retries=1)

    def phase_with_two_request_retries():
        ex._request_retries += 2  # lo que suma request_retry durante la fase
        return "ok"

    assert ex._call_with_backoff(phase_with_two_request_retries, "implement", "CR-T") == "ok"
    st = state(run)
    assert st["llm_retries"] == 2 and "2 backoff retries" in st["last_llm_note"]


def test_long_prompt_fields_are_visibly_truncated():
    p = ADKExecutor._prompt("review", {"change_id": "CR-T", "git_diff": "x" * 20_000})
    assert "[TRUNCATED 8000 chars" in p


# ---------------------------------------------------------------- contexto por fase
class Capture(FakeExecutor):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.ctx: dict[str, dict] = {}

    def run_agent(self, phase, context):
        self.ctx[phase] = context
        return super().run_agent(phase, context)


def test_fix_receives_the_accepted_findings_text(sandbox):  # noqa: F811
    run = sandbox()
    ex = Capture(review_report="# Review\n\nRF-01 | MUST FIX | race condition in register\n")
    drive(run, ex, stop_at="review")
    decide(run, RF_01="ACCEPTED")
    approve(run, "review")
    drive(run, ex, stop_at="review")
    fix = ex.ctx["fix"]["accepted_blocking_findings"]
    assert "RF-01" in fix and "race condition in register" in fix


def _sign(run, gate, decision, reason):
    import json
    from datetime import datetime, timezone

    (run / f"human-{gate}-decision.json").write_text(json.dumps({
        "decision": decision, "reason": reason, "recorded_by": "Tony (Product Owner)",
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }), encoding="utf-8")


def test_gate_reasons_reach_the_phases_that_follow(sandbox):  # noqa: F811
    run = sandbox()
    ex = Capture()
    drive(run, ex, stop_at="requirements")
    _sign(run, "requirements", "MODIFIED", "No existe AC-04; el texto es 'en conflicto'")
    drive(run, ex, stop_at="plan")
    plan_notes = ex.ctx["plan"]["human_gate_notes"]
    assert "gate requirements: MODIFIED por Tony (Product Owner)" in plan_notes
    assert "No existe AC-04" in plan_notes
    _sign(run, "plan", "MODIFIED", "T4 pertenece a AC-01")
    drive(run, ex, stop_at="review")
    for phase in ("implement", "test_analysis", "review"):
        notes = ex.ctx[phase]["human_gate_notes"]
        assert "No existe AC-04" in notes and "T4 pertenece a AC-01" in notes, phase
    prompt = ADKExecutor._prompt("implement", ex.ctx["implement"])
    assert "HUMAN_GATE_NOTES:\n- gate requirements: MODIFIED" in prompt


def test_a_fixed_finding_is_marked_resolved_and_does_not_fix_again(sandbox):  # noqa: F811
    from factory_app import services
    from factory_app.context import project

    run = sandbox()
    reviewer = "Tester (Human Reviewer)"
    ex = Capture(review_report="# Review\n\nRF-01 | MUST FIX | race condition in register\n")
    drive(run, ex, stop_at="review")
    with pytest.raises(services.FactoryError, match="ronda anterior"):
        services.decide_findings(project(), "CR-T", {"RF-01": "RESOLVED"}, reviewer)
    services.decide_findings(project(), "CR-T", {"RF-01": "ACCEPTED"}, reviewer)
    approve(run, "review")
    drive(run, ex, stop_at="review")  # fix + re-review: el Reviewer vuelve a nombrar RF-01
    assert services.previously_fixed(run) == {"RF-01"}
    services.decide_findings(project(), "CR-T", {"RF-01": {
        "decision": "RESOLVED", "reason": "corregido y verificado"}}, reviewer)
    approve(run, "review")
    drive(run, ex)
    st = state(run)
    assert st["status"] == "READY FOR HUMAN MERGE"
    assert st["review_rounds"] == 1  # RESOLVED no abre otra ronda de fix


def test_only_findings_sent_to_the_fix_can_be_resolved(sandbox):  # noqa: F811
    from factory_app import services
    from factory_app.context import project

    run = sandbox()
    reviewer = "Tester (Human Reviewer)"
    ex = Capture(review_report="# Review\n\nRF-01 | MUST FIX | race\nRF-02 | SHOULD FIX | nombre\n")
    drive(run, ex, stop_at="review")
    # RF-02 aceptado SIN "corregir en este ciclo": queda registrado, no va al Coder Fix
    services.decide_findings(project(), "CR-T", {"RF-01": "ACCEPTED", "RF-02": "ACCEPTED"},
                             reviewer)
    approve(run, "review")
    drive(run, ex, stop_at="review")
    assert services.previously_fixed(run) == {"RF-01"}
    assert state(run)["fixed_findings"] == ["RF-01"]
    with pytest.raises(services.FactoryError, match=r"ronda anterior.*RF-02"):
        services.decide_findings(project(), "CR-T", {"RF-02": "RESOLVED"}, reviewer)
    services.decide_findings(project(), "CR-T", {"RF-01": "RESOLVED"}, reviewer)


def test_open_human_findings_carry_over_to_the_next_round(sandbox):  # noqa: F811
    from factory_app import services
    from factory_app.context import project

    run = sandbox()
    reviewer = "Tester (Human Reviewer)"
    # el Reviewer nunca menciona los HR: antes desaparecian en la ronda siguiente
    ex = Capture(review_report="# Review\n\nRF-01 | OPTIONAL | nombre\n")
    drive(run, ex, stop_at="review")
    added = services.decide_findings(project(), "CR-T", {"RF-01": "REJECTED"}, reviewer, [
        {"severity": "MUST FIX", "title": "fix"},
        {"severity": "SHOULD FIX", "title": "luego"},
        {"severity": "SHOULD FIX", "title": "no"},
    ])
    assert all(d["reason"] == "" for d in added["decisions"] if d["finding_id"] != "RF-01")
    services.decide_findings(project(), "CR-T", {"HR-02": "DEFERRED", "HR-03": "REJECTED"},
                             reviewer)
    approve(run, "review")
    drive(run, ex, stop_at="review")  # fix de HR-01 + re-review
    ids = services.report_finding_ids(run)
    assert {"HR-01", "HR-02"} <= ids and "HR-03" not in ids  # HR-03 (REJECTED) cerrado
    assert ORCH.finding_severities(run)["HR-01"] == "MUST FIX"
    pending = services.decide_findings(project(), "CR-T", {"HR-02": "DEFERRED"}, reviewer)
    assert "HR-01" in pending["pending"]  # sigue pidiendo clasificacion
    services.decide_findings(project(), "CR-T", {"HR-01": "RESOLVED", "HR-02": "DEFERRED"},
                             reviewer)
    approve(run, "review")
    drive(run, ex)
    assert state(run)["status"] == "READY FOR HUMAN MERGE"


def test_human_findings_keep_numbering_after_a_fix_round(sandbox):  # noqa: F811
    from factory_app import services
    from factory_app.context import project

    run = sandbox()
    reviewer = "Tester (Human Reviewer)"
    ex = Capture(review_report="# Review\n\nRF-01 | OPTIONAL | nombre\n")
    drive(run, ex, stop_at="review")
    added = [{"severity": "MUST FIX", "title": "null no debe lanzar"}]
    first = services.decide_findings(project(), "CR-T", {"RF-01": "REJECTED"}, reviewer, added)
    assert first["added"] == ["HR-01"]
    approve(run, "review")
    drive(run, ex, stop_at="review")  # fix de HR-01; 08b queda archivado como -round0
    assert (run / "08b-human-review-findings-round0.md").is_file()
    # HR-01 (aceptado y corregido) sigue en la ronda nueva: se clasifica alli
    second = services.decide_findings(project(), "CR-T", {"HR-01": "RESOLVED"}, reviewer, [
        {"severity": "SHOULD FIX", "title": "otro"}])
    assert second["added"] == ["HR-02"]  # no reutiliza el HR-01 ya corregido


def _decide_with(run, **decisions):
    """Clasificacion con campos nuevos (motivo, "corregir en este ciclo") registrada AHORA."""
    import json
    from datetime import datetime, timezone

    (run / "human-findings-decisions.json").write_text(json.dumps({
        "decisions": [{"finding_id": fid.replace("_", "-"), **d} for fid, d in decisions.items()],
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }), encoding="utf-8")


def test_a_should_fix_marked_by_the_reviewer_triggers_the_fix_with_its_reason(sandbox):  # noqa: F811
    run = sandbox()
    ex = Capture(review_report="# Review\n\nRF-01 | SHOULD FIX | AC-03 | js/app.js | sin usar\n")
    drive(run, ex, stop_at="review")
    _decide_with(run, RF_01={"decision": "ACCEPTED", "blocking": True,
                             "reason": "index.html debe cargar js/sync.js"})
    approve(run, "review")
    drive(run, ex, stop_at="review")
    fix = ex.ctx["fix"]["accepted_blocking_findings"]
    assert "RF-01" in fix and "Nota del Human Reviewer: index.html debe cargar js/sync.js" in fix
    table = (run / "10-human-review-decisions.md").read_text(encoding="utf-8")
    row = "| RF-01 | SHOULD FIX | ACCEPTED | yes (human) | index.html debe cargar js/sync.js"
    assert row in table


def test_the_blocking_mark_needs_an_accepting_verdict(sandbox):  # noqa: F811
    run = sandbox()
    ex = Capture(review_report="# Review\n\nRF-01 | SHOULD FIX | naming\n")
    drive(run, ex, stop_at="review")
    _decide_with(run, RF_01={"decision": "DEFERRED", "blocking": True})
    exc = drive(run, ex, stop_at="release")
    assert exc.gate == "release" and "fix" not in ex.ctx  # un DEFERRED nunca cambia codigo


def test_fix_after_verification_fail_receives_the_failure(sandbox):  # noqa: F811
    run = sandbox()
    ex = Capture(verify_fail=1)
    drive(run, ex, stop_at="review")
    assert "2 failed" in ex.ctx["fix"]["verification_summary"]


def test_coder_and_test_analyst_receive_the_change_request(sandbox):  # noqa: F811
    run = sandbox()
    ex = Capture()
    drive(run, ex, stop_at="review")
    assert "AC-CRT.1" in ex.ctx["implement"]["cr_text"]
    assert "AC-CRT.1" in ex.ctx["test_analysis"]["cr_text"]
    assert "git_diff" in ex.ctx["test_analysis"]
