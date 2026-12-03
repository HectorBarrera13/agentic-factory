"""Maquina de estados: cortes a media fase y topes de rondas por fallo.

- Un Coder cortado (proceso muerto, Studio reiniciado, error del modelo agotado) dejaba
  escrituras a medias y cada Avanzar se bloqueaba por "cambios sin commitear".
- El tope de rondas de verificacion era del run entero: un fallo nuevo tras un fix de review
  escalaba al instante "tras 3 rondas" sin que el Coder tuviera una sola ronda para el.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from factory_app import orchestrator as ORCH
from factory_app.context import project
from factory_app.orchestrator import AwaitingHuman, Blocked, FakeExecutor
from tests.factory.test_orchestrator import (
    _git_repo,
    approve,
    decide,
    drive,
    sandbox,  # noqa: F401  (fixture)
    state,
    work,
)


class DiesMidCoder(FakeExecutor):
    """La primera vez, el Coder escribe a medias y la fase se corta antes de terminar."""

    def __init__(self, phase="implement", **kw):
        super().__init__(**kw)
        self.phase, self.armed, self.coder_calls = phase, True, 0

    def run_agent(self, phase, context):
        if phase in ("implement", "fix"):
            self.coder_calls += 1
        if phase == self.phase and self.armed:
            self.armed = False
            work("campusflow/service.py").write_text("PARCIAL = 1\n")
            raise RuntimeError("proceso cortado")
        return super().run_agent(phase, context)


def _events(run):
    return [json.loads(line) for line in
            (run / "activity.jsonl").read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("phase", ["implement", "test_analysis"])
def test_an_interrupted_coder_phase_is_redone_from_its_start(sandbox, phase):  # noqa: F811
    run = sandbox()
    root = run.parents[1]
    git = _git_repo(root)
    ex = DiesMidCoder(phase)
    with pytest.raises(RuntimeError):
        drive(run, ex)
    assert state(run)["status"] == "IMPLEMENT_PENDING"
    final = drive(run, ex)  # Avanzar otra vez: no se queda bloqueado por la escritura a medias
    assert final["status"] == "READY FOR HUMAN MERGE"
    assert [e for e in _events(run) if e["kind"] == "phase_recovered"]
    wt = project().work_root("CR-T")
    assert (wt / "campusflow" / "service.py").read_text() == "VALUE = 1\n"  # nada a medias
    assert not subprocess.run([git, "status", "--porcelain"], cwd=wt, capture_output=True,
                              text=True).stdout.strip()


class FixesSomething(FakeExecutor):
    def run_agent(self, phase, context):
        if phase == "fix":
            work("campusflow/service.py").write_text("VALUE = 2\n")
        return super().run_agent(phase, context)


def test_human_edits_in_a_finished_phase_still_block(sandbox):  # noqa: F811
    """La recuperacion solo deshace una fase cortada; cambios ajenos siguen bloqueando."""
    run = sandbox()
    _git_repo(run.parents[1])
    drive(run, FixesSomething(verify_fail=1), stop_at="review")
    assert not state(run).get("implement_inflight")
    work("campusflow/service.py").write_text("MANUAL = 1\n")
    st = json.loads((run / "factory-state.json").read_text(encoding="utf-8"))
    st.update(status="IMPLEMENT_PENDING", fix_reason="verification FAIL", awaiting_gate="")
    (run / "factory-state.json").write_text(json.dumps(st), encoding="utf-8")
    with pytest.raises(Blocked, match="sin commitear"):
        drive(run, FakeExecutor())


class AnnouncesThenFixes(FakeExecutor):
    """CR-10: el Coder dice "sustituire las pruebas..." y termina el turno sin escribir; al
    insistirle en la misma fase, aplica el cambio."""

    def __init__(self):
        super().__init__(review_report="RF-01 | MUST FIX | x\nMUST FIX: 1\n")
        self.fix_calls = 0
        self.reminders: list[str] = []

    def run_agent(self, phase, context):
        if phase == "implement":
            work("campusflow/service.py").write_text("VALUE = 10\n")
        if phase == "fix":
            self.fix_calls += 1
            self.reminders.append(context.get("contract_reminder", ""))
            if self.fix_calls == 2:
                work("campusflow/service.py").write_text("VALUE = 2\n")
            else:
                return {"report": "Estoy revisando: sustituire las pruebas por otras."}
        if phase == "review" and self.fix_calls:
            return {"report": "# Review\n\nMUST FIX: 0\n"}
        return super().run_agent(phase, context)


def test_a_coder_turn_without_changes_is_retried_in_the_same_round(sandbox):  # noqa: F811
    run = sandbox()
    _git_repo(run.parents[1])
    ex = AnnouncesThenFixes()
    drive(run, ex, stop_at="review")
    decide(run, RF_01="ACCEPTED")
    approve(run, "review")
    with pytest.raises(AwaitingHuman):
        ORCH.advance("CR-T", ex)
    assert ex.fix_calls == 2  # una insistencia bastó
    assert not ex.reminders[0] and "did NOT close the round" in ex.reminders[1]
    assert "sustituire las pruebas" in ex.reminders[1]  # ve lo que prometio
    kinds = [e["kind"] for e in _events(run)]
    assert kinds.count("coder_retry") == 1 and "fix_no_changes" not in kinds
    assert state(run)["review_rounds"] == 1  # la insistencia no gasta rondas


class FailsAgainAfterReviewFix(FakeExecutor):
    """Verificacion: falla 3 veces (3 rondas), pasa, review pide un fix y vuelve a fallar 1."""

    def __init__(self):
        super().__init__()
        self.reviews = self.verifs = 0

    def run_agent(self, phase, context):
        if phase == "review":
            self.reviews += 1
            if self.reviews == 1:
                return {"report": "# Review\n\nRF-01 | MUST FIX | x\nMUST FIX: 1\n"}
        return super().run_agent(phase, context)

    def run_verification(self):
        self.verifs += 1
        self._verify_calls += 1
        fail = self.verifs <= 3 or self.verifs == 5
        return {"ok": not fail, "results": [{
            "command": "pytest", "kind": "pytest", "returncode": 1 if fail else 0,
            "stdout": "1 failed, 5 passed" if fail else "6 passed", "stderr": ""}]}


def test_a_new_verification_failure_gets_its_own_fix_rounds(sandbox):  # noqa: F811
    run = sandbox()
    ex = FailsAgainAfterReviewFix()
    exc = drive(run, ex, stop_at="review")
    assert isinstance(exc, AwaitingHuman)
    assert state(run)["verify_rounds"] == 3 and state(run)["verify_streak"] == 0
    decide(run, RF_01="ACCEPTED")
    approve(run, "review")
    final = drive(run, ex)
    assert final["status"] == "READY FOR HUMAN MERGE", final.get("stop_reason")
    st = state(run)
    assert st["verify_rounds"] == 4  # total del run, para la evidencia
    rounds = [e["n"] for e in _events(run) if e["kind"] == "fix_round" and e["fix"] == "verify"]
    assert rounds == [1, 2, 3, 1]


class OneShouldFix(FakeExecutor):
    def run_agent(self, phase, context):
        if phase == "review":
            return {"report": "# Review\n\nRF-01 | SHOULD FIX | tests\nSHOULD FIX: 1\n"}
        return super().run_agent(phase, context)


def _reopen_review_gate(run):
    """El gate review se reabre (otra apertura): lo clasificado antes ya no vale."""
    import time

    st = state(run)
    time.sleep(0.01)
    st["gate_opened_at"] = ORCH._now_precise()
    (run / "factory-state.json").write_text(json.dumps(st), encoding="utf-8")


def test_a_stale_classification_never_approves_the_review_gate(sandbox):  # noqa: F811
    """CR-10: Studio contaba una clasificacion de una apertura anterior del gate; el motor la
    descartaba y un finding marcado 'corregir en este ciclo' llego al release sin fix."""
    from factory_app import services
    from factory_app.roles import FactoryError

    run = sandbox()
    ex = OneShouldFix()
    drive(run, ex, stop_at="review")
    services.decide_findings(project(), "CR-T", {"RF-01": {"decision": "ACCEPTED",
                                                           "blocking": True}},
                             "Rita (Human Reviewer)")
    _reopen_review_gate(run)
    # el servicio usa el mismo criterio que el motor: la clasificacion vieja no cuenta
    with pytest.raises(FactoryError, match="sin clasificar"):
        services.approve_gate(project(), "CR-T", "review", "APPROVED", "ok",
                              "Rita (Human Reviewer)")
    assert not (run / "human-review-decision.json").exists()  # nada firmado
    # la clasificacion de ESTA apertura si cuenta
    services.decide_findings(project(), "CR-T", {"RF-01": "REJECTED"}, "Rita (Human Reviewer)")
    services.approve_gate(project(), "CR-T", "review", "APPROVED", "ok", "Rita (Human Reviewer)")


def test_classifying_again_does_not_revive_stale_decisions(sandbox):  # noqa: F811
    from factory_app import services

    run = sandbox()

    class TwoFindings(FakeExecutor):
        def run_agent(self, phase, context):
            if phase == "review":
                return {"report": "RF-01 | SHOULD FIX | a\nRF-02 | SHOULD FIX | b\n"}
            return super().run_agent(phase, context)

    drive(run, TwoFindings(), stop_at="review")
    services.decide_findings(project(), "CR-T", {"RF-01": "ACCEPTED"}, "Rita (Human Reviewer)")
    _reopen_review_gate(run)
    out = services.decide_findings(project(), "CR-T", {"RF-02": "REJECTED"},
                                   "Rita (Human Reviewer)")
    assert [d["finding_id"] for d in out["decisions"]] == ["RF-02"]
    assert out["pending"] == ["RF-01"]


def test_a_persistent_failure_still_escalates_at_the_cap(sandbox):  # noqa: F811
    run = sandbox()
    cap = project().config.limits.verify_rounds
    with pytest.raises(Blocked):
        drive(run, FakeExecutor(verify_fail=cap + 1))
    st = state(run)
    assert st["status"] == "ESCALATED"
    assert st["stop_reason"] == f"verification FAIL tras {cap} rondas de fix (tope {cap})"
