"""Reanudar desde el gate: un run escalado por agotar rondas DESPUES del plan vuelve a la
implementacion en el MISMO intento (como una pausa), sin rehacer intake ni gates firmados.

Caso real (CR-10): el Coder rompio archivos, la verificacion agoto 3 rondas y la unica salida
era Reintentar (intento nuevo, intake y todos los gates) aunque requisitos y plan estaban bien.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from factory_app import orchestrator as ORCH
from factory_app import services
from factory_app.context import project
from factory_app.orchestrator import AwaitingHuman, Blocked, FakeExecutor
from factory_app.roles import FactoryError
from tests.factory.test_orchestrator import (
    CoderWrites,
    _git_repo,
    drive,
    sandbox,  # noqa: F401  (fixture)
    state,
)

TL = "Tomas (Tech Lead)"


class Counting(FakeExecutor):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.phases: list[str] = []

    def run_agent(self, phase, context):
        self.phases.append(phase)
        return super().run_agent(phase, context)


class CountingWriter(Counting):
    def run_agent(self, phase, context):
        if phase == "implement":
            (project().work_root(context["change_id"]) / "campusflow" / "service.py").write_text(
                "VALUE = 3\n")
        return super().run_agent(phase, context)


class KeepsTrying(CoderWrites):
    """Rompe en implement y en cada ronda de fix cambia algo (sin arreglarlo): la
    verificacion sigue fallando hasta escalar. Un fix sin cambios ya no gasta rondas: se
    bloquea (finish_contract)."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.tries = 0

    def run_agent(self, phase, context):
        if phase == "fix":
            self.tries += 1
            (project().work_root(context["change_id"]) / "campusflow" / "intento.py").write_text(
                f"INTENTO = {self.tries}\n")
        return super().run_agent(phase, context)


def _escalate_by_verification(run, ex=None):
    cap = project().config.limits.verify_rounds
    ex = ex or Counting(verify_fail=cap + 1)
    with pytest.raises(Blocked):
        drive(run, ex)
    st = state(run)
    assert st["status"] == "ESCALATED" and st["stop_reason"].startswith("verification FAIL")
    return ex


def test_a_verification_escalation_resumes_in_the_same_attempt(sandbox):  # noqa: F811
    run = sandbox()
    _escalate_by_verification(run)
    assert ORCH.resume_point(state(run)) == {"gate": "plan", "reason": state(run)["stop_reason"],
                                             "damaged": []}
    st = services.resume_run(project(), "CR-T", "el Coder rompio archivos", TL)
    assert st["status"] == "VERIFY_PENDING" and st["verify_rounds"] == 0
    assert st.get("attempt", 1) == 1 and not st["stop_reason"] and not st.get("awaiting_gate")
    gates = st["human_gates"]
    assert gates["requirements"] == "APPROVED" and gates["plan"] == "APPROVED"
    assert st["resumes"][0]["from_gate"] == "plan" and st["resumes"][0]["by"] == TL
    assert (run / "00-reanudacion-1.md").is_file()
    # sigue desde la verificacion: sin intake, sin planner, sin gates ya firmados
    ex = Counting()
    with pytest.raises(AwaitingHuman) as exc:
        ORCH.advance("CR-T", ex)
    assert exc.value.gate == "review"
    assert ex.phases == ["review", "security"]


@pytest.mark.parametrize("reset_code", [False, True])
def test_roles_after_the_gate_start_a_fresh_cli_session(sandbox, reset_code):  # noqa: F811
    """CR-10: la sesion del Coder recordaba 'app.js es PLACEHOLDER, no puedo' y siguio sin
    escribir tras reanudar; el plan y el intake conservan la suya."""
    from factory_app import cli_sessions

    run = sandbox()
    _escalate_by_verification(run)
    for role in ("intake", "planner", "coder", "test_analyst", "reviewer"):
        cli_sessions.put(run, role, {"session_id": f"s-{role}", "provider": "codex_cli"})
    services.resume_run(project(), "CR-T", "contexto envenenado", TL, reset_code=reset_code)
    left = cli_sessions.load(run)
    assert set(left) == {"intake", "planner"}


def test_a_failing_resume_gets_fresh_fix_rounds(sandbox):  # noqa: F811
    run = sandbox()
    _escalate_by_verification(run)
    services.resume_run(project(), "CR-T", "otra vuelta", TL)
    ex = Counting(verify_fail=1)
    with pytest.raises(AwaitingHuman):
        ORCH.advance("CR-T", ex)
    assert ex.phases[0] == "fix" and state(run)["verify_rounds"] == 1


def test_reset_discards_the_code_but_keeps_it_in_a_saved_branch(sandbox):  # noqa: F811
    run = sandbox()
    root = run.parents[1]
    git = _git_repo(root)
    cap = project().config.limits.verify_rounds
    _escalate_by_verification(run, KeepsTrying("campusflow/service.py", "ROTO = 1\n",
                                               verify_fail=cap + 1))
    before = state(run)
    broken = subprocess.run([git, "rev-parse", before["branch"]], cwd=root, capture_output=True,
                            text=True).stdout.strip()
    st = services.resume_run(project(), "CR-T", "reimplementar", TL, reset_code=True)
    assert st["status"] == "IMPLEMENT_PENDING" and st["iterations"] == 0
    assert st["human_gates"]["review"] == "PENDING" and st["verification"]["status"] == "NOT_RUN"
    saved = st["resumes"][0]["saved_branch"]
    assert saved == f"{before['branch']}-reanudacion1"
    assert subprocess.run([git, "rev-parse", saved], cwd=root, capture_output=True,
                          text=True).stdout.strip() == broken  # nada se pierde
    wt = project().work_root("CR-T")
    assert (wt / "campusflow" / "service.py").read_text() == "VALUE = 1\n"  # commit base
    # artefactos de la implementacion archivados; CR, intake, plan y firmas se quedan
    archived = {p.name for p in (run / "reanudaciones" / "1").iterdir()}
    assert {"05-coder-report.md", "07-verification.txt"} <= archived
    for kept in ("01-intake-report.md", "03-implementation-plan.md", "human-plan-decision.json"):
        assert (run / kept).is_file()
    assert not (run / "05-coder-report.md").exists()
    ex = CountingWriter()  # reimplementa de verdad: un implement sin cambios se insiste
    with pytest.raises(AwaitingHuman) as exc:
        ORCH.advance("CR-T", ex)
    assert exc.value.gate == "review"
    assert ex.phases[:2] == ["implement", "test_analysis"] and "intake" not in ex.phases


def test_keeping_the_code_restores_files_the_run_left_as_placeholders(sandbox):  # noqa: F811
    """CR-10 tras reanudar: js/app.js seguia en 'PLACEHOLDER', el Coder no podia rehacer un
    archivo que ya no veia y las 3 rondas nuevas terminaron sin cambios."""
    run = sandbox()
    root = run.parents[1]
    git = _git_repo(root)
    original = "".join(f"LINE_{i} = {i}\n" for i in range(60))
    (root / "campusflow" / "service.py").write_text(original)
    subprocess.run([git, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "big"],
                   cwd=root, check=True)
    cap = project().config.limits.verify_rounds
    _escalate_by_verification(run, KeepsTrying("campusflow/service.py", "PLACEHOLDER",
                                               verify_fail=cap + 1))
    point = ORCH.resume_point(state(run))
    assert [d["path"] for d in point["damaged"]] == ["campusflow/service.py"]
    assert "relleno" in point["damaged"][0]["why"]
    st = services.resume_run(project(), "CR-T", "archivo roto", TL)
    assert st["status"] == "VERIFY_PENDING" and st["resumes"][0]["restored"] == [
        "campusflow/service.py"]
    wt = project().work_root("CR-T")
    assert (wt / "campusflow" / "service.py").read_text() == original
    # queda comiteado en la rama del run (la verificacion y el diff lo ven)
    show = subprocess.run([git, "show", f"{st['branch']}:campusflow/service.py"], cwd=root,
                          capture_output=True, text=True).stdout
    assert show == original
    assert "restaurados" in (run / "00-reanudacion-1.md").read_text(encoding="utf-8")


def test_a_review_rounds_escalation_is_resumable_too(sandbox):  # noqa: F811
    from tests.factory.test_orchestrator import AlwaysMustFix, approve, decide

    run = sandbox()
    ex = AlwaysMustFix()
    with pytest.raises(Blocked):
        for _ in range(ORCH.MAX_FIX_ROUNDS + 2):
            drive(run, ex, stop_at="review")
            decide(run, RF_01="ACCEPTED")
            approve(run, "review")
    st = state(run)
    assert st["stop_reason"].startswith("findings bloqueantes")
    assert st["pending_fix"]["blocking"] == ["RF-01"]
    assert ORCH.resume_point(st)["gate"] == "plan"
    # CR-10: reanudar volvia a verificar y reabria el gate con el reporte viejo, sin Reviewer
    # y sin mandar RF-01 al Coder. Lo aceptado va al Coder con rondas de review nuevas.
    st = services.resume_run(project(), "CR-T", "el Coder no cerro RF-01", TL)
    assert st["status"] == "IMPLEMENT_PENDING" and st["review_rounds"] == 1
    assert "RF-01" in st["fix_reason"] and not st.get("pending_fix")
    counting = Counting()
    with pytest.raises(AwaitingHuman) as exc:
        ORCH.advance("CR-T", counting)
    assert exc.value.gate == "review"
    assert counting.phases == ["fix", "review", "security"]  # fix, y el Reviewer revisa otra vez


def test_after_a_resume_the_review_gate_never_reopens_on_a_stale_report(sandbox):  # noqa: F811
    """Un escalado de verificacion tras un review: al reanudar, el Reviewer corre de nuevo."""
    run = sandbox()
    _escalate_by_verification(run)
    st = state(run)
    st["reviewed_round"] = st.get("iterations", 0)  # como si ya hubiera reporte de esta ronda
    (run / "08-review-report.md").write_text("RF-01 | MUST FIX | viejo\nMUST FIX: 1\n")
    (run / "factory-state.json").write_text(json.dumps(st), encoding="utf-8")
    services.resume_run(project(), "CR-T", "x", TL)
    ex = Counting()
    with pytest.raises(AwaitingHuman):
        ORCH.advance("CR-T", ex)
    assert "review" in ex.phases


@pytest.mark.parametrize("decision", ["REJECTED", "DEFERRED"])
def test_a_human_rejection_is_not_resumable(sandbox, decision):  # noqa: F811
    run = sandbox()
    drive(run, FakeExecutor(), decisions={"plan": decision})
    assert state(run)["status"] == "ESCALATED"
    assert ORCH.resume_point(state(run)) is None
    with pytest.raises(FactoryError, match="Reintentar"):
        services.resume_run(project(), "CR-T", "x", TL)


def test_only_the_plan_signers_can_resume(sandbox):  # noqa: F811
    run = sandbox()
    _escalate_by_verification(run)
    with pytest.raises(FactoryError, match="Rol no autorizado"):
        services.resume_run(project(), "CR-T", "x", "Rita (Release Manager)")
    with pytest.raises(FactoryError, match="motivo"):
        services.resume_run(project(), "CR-T", "  ", TL)
    assert state(run)["status"] == "ESCALATED"
