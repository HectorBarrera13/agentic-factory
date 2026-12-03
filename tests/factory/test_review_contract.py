"""Re-review con veredicto verificable: finish_review comprobado contra el diff y el reporte.

CR-10: tras el fix de RF-01 el Reviewer respondio `MUST FIX: 0 / SHOULD FIX: 0` sin abrir un
archivo ni juzgar RF-01, y el gate se aprobo sobre eso.
"""

from __future__ import annotations

import json

import pytest

from factory_app import orchestrator as ORCH
from factory_app import review_contract as R
from factory_app import services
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

CHANGED = {"js/app.js", "tests/app-search.test.mjs"}


# ---------------------------------------------------------------- herramienta
def _rnd(required=("RF-01",)):
    return R.ReviewRound(required=list(required), changed=set(CHANGED))


def test_outside_a_re_review_the_tool_records_nothing():
    assert "nada que juzgar" in R.finish_review(["RF-01: RESOLVED: js/app.js:3 ok ok"], "")["note"]


def test_every_fixed_finding_gets_one_verdict():
    rnd = _rnd(("RF-01", "RF-02"))
    with R.expecting(rnd):
        out = R.finish_review(["RF-01: RESOLVED: js/app.js:12 ahora llama searchNotes"], "")
        assert not out["ok"] and "falta el veredicto de RF-02" in out["error"]
        out = R.finish_review(["RF-01: ok: algo"], "")
        assert not out["ok"] and "formato" in out["error"]
        out = R.finish_review(["RF-01: PERSISTS: x", "RF-01: RESOLVED: y"], "")
        assert not out["ok"] and "dos veces" in out["error"]
        out = R.finish_review(["RF-01: RESOLVED: js/app.js:12 ahora llama searchNotes",
                               "RF-02: PERSISTS: el test sigue usando regex sobre el fuente",
                               "RF-07: PERSISTS: otra cosa distinta"], "")
        assert not out["ok"] and "RF-07 no se mando corregir" in out["error"]
        out = R.finish_review(["rf-01: resuelto: js/app.js:12 ahora llama searchNotes",
                               "RF-02: persiste: el test sigue usando regex sobre el fuente"], "")
    assert out["ok"] and rnd.declared["RF-01"][0] == R.RESOLVED
    assert rnd.declared["RF-02"][0] == R.PERSISTS


def test_resolved_needs_evidence_in_a_changed_file():
    with R.expecting(rnd := _rnd()):
        out = R.finish_review(["RF-01: RESOLVED: se ve bien ahora, ya quedo"], "")
        assert not out["ok"] and "archivo que cambio" in out["error"]
        out = R.finish_review(["RF-01: RESOLVED: docs/README.md:3 lo explica bien"], "")
        assert not out["ok"]
        assert R.finish_review(["RF-01: RESOLVED: tests/app-search.test.mjs:40 ejecuta app"],
                               "")["ok"]
    assert rnd.declared


def test_the_report_must_agree_with_the_verdicts():
    rnd = _rnd()
    rnd.declared = {"RF-01": (R.PERSISTS, "el test sigue usando regex")}
    assert "no lo lista" in R.problems(rnd.declared, rnd, "MUST FIX: 0\n")[0]
    assert not R.problems(rnd.declared, rnd, "RF-01 | SHOULD FIX | - | t:1 | regex\n")
    rnd.declared = {"RF-01": (R.RESOLVED, "js/app.js:12 llama searchNotes")}
    assert "lo deja como MUST FIX" in R.problems(rnd.declared, rnd, "RF-01 | MUST FIX | x\n")[0]
    assert not R.problems(rnd.declared, rnd, "MUST FIX: 0\nSHOULD FIX: 0\n")


def test_which_findings_each_agent_judges():
    reason = "findings bloqueantes aceptados: RF-01, SEC-02, HR-01"
    assert R.fixed_ids(reason, "review") == ["RF-01", "HR-01"]
    assert R.fixed_ids(reason, "security") == ["SEC-02"]
    assert R.fixed_ids("verification FAIL", "review") == []


# ---------------------------------------------------------------- orquestador
class Silent(FakeExecutor):
    """El Reviewer de CR-10: en la re-review responde '0 findings' sin juzgar el fix."""

    auto_verdicts = False

    def __init__(self):
        super().__init__(review_report="# Review\n\nRF-01 | MUST FIX | campusflow/service.py:1 "
                         "valor\nMUST FIX: 1\n")
        self.reviews = 0
        self.contracts: list[str] = []

    def run_agent(self, phase, context):
        if phase in ("implement", "fix"):
            work("campusflow/service.py").write_text(f"VALUE = {10 + self.reviews}\n")
        if phase == "review":
            self.reviews += 1
            self.contracts.append(context.get("review_contract", ""))
        return super().run_agent(phase, context)


def _to_re_review(run, ex):
    _git_repo(run.parents[1])
    drive(run, ex, stop_at="review")
    decide(run, RF_01="ACCEPTED")
    approve(run, "review")


def test_a_re_review_without_verdicts_never_opens_the_gate(sandbox):  # noqa: F811
    run = sandbox()
    ex = Silent()
    _to_re_review(run, ex)
    with pytest.raises(Blocked, match="no cerro la re-review"):
        ORCH.advance("CR-T", ex)
    st = state(run)
    assert st["blocked"]["cause"] == "reviewer_incomplete" and st["status"] == "REVIEW_PENDING"
    assert not st.get("awaiting_gate")
    assert ex.reviews == 2 + ORCH.NO_CHANGE_RETRIES  # 1a review + re-review con insistencias
    assert ex.contracts[0] == "" and "RF-01" in ex.contracts[1]  # solo la re-review
    kinds = [json.loads(line)["kind"] for line in
             (run / "activity.jsonl").read_text(encoding="utf-8").splitlines()]
    assert kinds.count("reviewer_retry") == ORCH.NO_CHANGE_RETRIES
    assert "MUST FIX: 1" in (run / "08-review-report.md").read_text(encoding="utf-8")  # intacto


def test_a_judged_re_review_shows_the_verdict_to_the_human(sandbox):  # noqa: F811
    class Judges(Silent):
        def run_agent(self, phase, context):
            if phase == "review" and context.get("review_contract"):
                self.reviews += 1
                R.finish_review(["RF-01: RESOLVED: campusflow/service.py:1 valor correcto"], "ok")
                return {"report": "# Review\n\nMUST FIX: 0\nSHOULD FIX: 0\n"}
            return super().run_agent(phase, context)

    run = sandbox()
    ex = Judges()
    _to_re_review(run, ex)
    with pytest.raises(AwaitingHuman) as exc:
        ORCH.advance("CR-T", ex)
    assert exc.value.gate == "review"
    report = (run / "08-review-report.md").read_text(encoding="utf-8")
    assert "RF-01: resuelto — campusflow/service.py:1" in report
    # resuelto y verificado: queda cerrado, fuera de lo que se clasifica
    assert "RF-01" not in services.report_finding_ids(run)
    assert state(run)["review"]["must_fix"] == 0


class ClosesRF01(Silent):
    """CR-11: el Reviewer da RF-01 por resuelto y Security lo menciona como RESOLVED."""

    def run_agent(self, phase, context):
        if context.get("review_contract") and phase == "review":
            self.reviews += 1
            R.finish_review(["RF-01: RESOLVED: campusflow/service.py:1 valor correcto"], "ok")
            return {"report": "# Review\n\nMUST FIX: 0\nSHOULD FIX: 0\n"}
        if phase == "security" and self.reviews > 1:
            return {"report": "RF-01 | RESOLVED | AC | campusflow/service.py:1 | ok\nHIGH: 0\n"}
        return super().run_agent(phase, context)


def test_a_finding_the_re_review_closed_never_goes_back_to_the_coder(sandbox):  # noqa: F811
    """CR-11: RF-01 resuelto en la re-review volvio a la lista de findings; clasificarlo
    ACCEPTED lo mando otra vez al Coder. Cerrado por veredicto = fuera de la lista."""
    from factory_app.context import project
    from factory_app.roles import FactoryError

    run = sandbox()
    ex = ClosesRF01()
    _to_re_review(run, ex)
    with pytest.raises(AwaitingHuman):
        ORCH.advance("CR-T", ex)
    assert state(run)["resolved_by_review"] == ["RF-01"]
    assert "RF-01" not in services.report_finding_ids(run)  # no se clasifica
    with pytest.raises(FactoryError, match="ya los cerro"):
        services.decide_findings(project(), "CR-T", {"RF-01": "ACCEPTED"},
                                 "Rita (Human Reviewer)")
    # aprobar no exige clasificarlo y no abre ronda de fix
    services.approve_gate(project(), "CR-T", "review", "APPROVED", "ok", "Rita (Human Reviewer)")
    with pytest.raises(AwaitingHuman) as exc:
        ORCH.advance("CR-T", ex)
    assert exc.value.gate == "release"
    st = state(run)
    assert st["review_rounds"] == 1 and st["status"] == "EVIDENCE_PENDING"
    record = (run / "10-human-review-decisions.md").read_text(encoding="utf-8")
    assert "Resolved by the re-review (verdict checked against the diff, closed): RF-01" in record


def test_accepted_blocking_ignores_a_closed_finding_even_with_a_stale_decision(sandbox):  # noqa: F811
    run = sandbox()
    st = {"resolved_by_review": ["RF-01"]}
    original = ORCH.findings_decisions
    try:
        ORCH.findings_decisions = lambda run_dir, state: {"decisions": [
            {"finding_id": "RF-01", "decision": "ACCEPTED", "blocking": True},
            {"finding_id": "RF-02", "decision": "ACCEPTED", "blocking": True}]}
        assert ORCH.accepted_blocking(run, st) == ["RF-02"]
    finally:
        ORCH.findings_decisions = original


def test_a_finding_that_persists_is_still_classified(sandbox):  # noqa: F811
    class Persists(Silent):
        def run_agent(self, phase, context):
            if context.get("review_contract") and phase == "review":
                self.reviews += 1
                R.finish_review(["RF-01: PERSISTS: el valor sigue mal en service.py:1"], "no")
                return {"report": "RF-01 | MUST FIX | - | campusflow/service.py:1 | sigue\n"
                                  "MUST FIX: 1\n"}
            return super().run_agent(phase, context)

    run = sandbox()
    ex = Persists()
    _to_re_review(run, ex)
    with pytest.raises(AwaitingHuman):
        ORCH.advance("CR-T", ex)
    assert state(run)["resolved_by_review"] == []
    assert "RF-01" in services.report_finding_ids(run)
