"""Fallos de verificacion que NO son del Change Request: entorno/config y fallos previos.

Un comando sin configurar, un ejecutable inexistente o tests que ya fallaban antes del cambio
bloquean el run (reanudable en su fase) sin gastar rondas de fix, sin escalar y sin obligar
a Reintentar. Solo los fallos atribuibles al cambio van al Coder.

FakeExecutor / sandbox: sin API key ni runs/ reales.
"""

from __future__ import annotations

import json

import pytest

from factory_app import orchestrator as ORCH
from factory_app import verify_triage as T
from factory_app.context import project
from factory_app.orchestrator import AwaitingHuman, Blocked, FakeExecutor
from tests.factory.test_orchestrator import (
    approve,
    drive,
    sandbox,  # noqa: F401  (fixture)
    state,
)


def res(command="npm test", rc=0, out="", err="", kind="exit_code"):
    return {"command": command, "kind": kind, "returncode": rc, "stdout": out, "stderr": err}


def run_of(*results):
    return {"ok": all(r["returncode"] == 0 for r in results), "results": list(results)}


PASS_TESTS = res("pytest", 0, "6 passed in 0.1s", kind="pytest")
ONE_FAILED = res("pytest", 1, "1 failed, 5 passed in 0.1s", kind="pytest")
TWO_FAILED = res("pytest", 1, "2 failed, 5 passed in 0.1s", kind="pytest")
MISSING_SCRIPT = res("npm run lint", 1, err='npm error Missing script: "lint"')
NOT_FOUND = res("pnpm test", None, err="comando no encontrado: pnpm")


# ---------------------------------------------------------------- clasificacion
@pytest.mark.parametrize(
    ("result", "baseline", "cause"),
    [
        (NOT_FOUND, None, T.ENVIRONMENT),
        (NOT_FOUND, run_of(res("pnpm test", 0)), T.ENVIRONMENT),  # ejecutable: siempre entorno
        (res(T.NO_COMMANDS, None, err="configure [[verify.commands]]"), None, T.ENVIRONMENT),
        (res("tool", 1, err="'tool' is not recognized as an internal or external command"),
         None, T.ENVIRONMENT),
        (MISSING_SCRIPT, None, T.ENVIRONMENT),
        # el script existia en la linea base: el cambio lo rompio (p. ej. lo borro)
        (MISSING_SCRIPT, run_of(res("npm run lint", 0)), T.CHANGE),
        (res("python -m pytest -q", 1, err="No module named pytest", kind="pytest"), None,
         T.ENVIRONMENT),
        (res("python -m pytest -q", 4, err="ERROR: usage: pytest", kind="pytest"), None,
         T.ENVIRONMENT),
        (res("python -m ruff check .", 2, kind="ruff"), None, T.ENVIRONMENT),
        (ONE_FAILED, None, T.CHANGE),  # sin linea base: como antes, al Coder
        (ONE_FAILED, run_of(PASS_TESTS), T.CHANGE),
        (ONE_FAILED, run_of(ONE_FAILED), T.PREEXISTING),
        (TWO_FAILED, run_of(ONE_FAILED), T.CHANGE),  # fallos NUEVOS sobre los previos
        (res("npm test", 1, "boom"), run_of(res("npm test", 1, "boom")), T.PREEXISTING),
        (res("npm test", None, err="timeout tras 120s"), run_of(res("npm test", 0)), T.CHANGE),
        (res("test-integrity", 1, kind="integrity"), None, T.CHANGE),
    ],
)
def test_each_failed_command_gets_a_cause(result, baseline, cause):
    assert T.classify(result, baseline)[0] == cause


def test_environment_wins_over_change_failures():
    t = T.triage(run_of(ONE_FAILED, MISSING_SCRIPT), run_of(PASS_TESTS))
    assert t["cause"] == T.ENVIRONMENT
    assert {f["cause"] for f in t["failures"]} == {T.CHANGE, T.ENVIRONMENT}


def test_a_change_failure_wins_over_preexisting_ones():
    base = run_of(ONE_FAILED, res("lint", 0))
    t = T.triage(run_of(ONE_FAILED, res("lint", 1, "E501")), base)
    assert t["cause"] == T.CHANGE


# ---------------------------------------------------------------- en el flujo
class Verifies(FakeExecutor):
    """Verificaciones guionadas: cada llamada consume la siguiente (la ultima se repite)."""

    def __init__(self, *runs, baseline=None):
        super().__init__(baseline=baseline)
        self.runs = list(runs)
        self.coder_calls = 0

    def run_agent(self, phase, context):
        if phase in ("implement", "fix"):
            self.coder_calls += 1
        return super().run_agent(phase, context)

    def run_verification(self):
        self._verify_calls += 1
        return self.runs.pop(0) if len(self.runs) > 1 else self.runs[0]


def _blocked_at_verify(run, ex):
    with pytest.raises(Blocked) as exc:
        drive(run, ex)
    return exc.value


def test_an_environment_failure_blocks_without_spending_fix_rounds(sandbox):  # noqa: F811
    run = sandbox()
    ex = Verifies(run_of(PASS_TESTS, MISSING_SCRIPT))
    cap = project().config.limits.verify_rounds
    for _ in range(cap + 2):  # bloquear de mas nunca escala
        _blocked_at_verify(run, ex)
    st = state(run)
    assert st["status"] == "VERIFY_PENDING"
    assert st["blocked"]["cause"] == "verify_environment"
    assert "Missing script" in st["blocked"]["reason"]
    assert st.get("verify_rounds", 0) == 0 and st.get("iterations", 0) == 0
    assert st["verification"]["cause"] == T.ENVIRONMENT
    assert ex.coder_calls == 1  # solo el implement: ninguna ronda de fix
    saved = json.loads((run / "07-verification.txt").read_text(encoding="utf-8"))
    assert saved["triage"]["cause"] == T.ENVIRONMENT
    # el humano arregla el comando: Avanzar repite SOLO la verificacion y sigue
    ex.runs = [run_of(PASS_TESTS, res("npm run lint", 0))]
    with pytest.raises(AwaitingHuman) as exc:
        ORCH.advance("CR-T", ex)
    assert exc.value.gate == "review"
    assert "blocked" not in state(run) and ex.coder_calls == 1


def test_preexisting_failures_block_and_new_ones_go_to_the_coder(sandbox):  # noqa: F811
    run = sandbox()
    ex = Verifies(run_of(ONE_FAILED), baseline=run_of(ONE_FAILED))
    _blocked_at_verify(run, ex)
    st = state(run)
    assert ex.baseline_calls == 1
    assert st["status"] == "VERIFY_PENDING" and st["blocked"]["cause"] == "verify_preexisting"
    assert st.get("verify_rounds", 0) == 0 and st["baseline_failures"] == ["pytest"]
    # el cambio agrega un fallo: eso SI es del cambio -> ronda de fix
    ex.runs = [run_of(TWO_FAILED), run_of(PASS_TESTS)]
    with pytest.raises(AwaitingHuman) as exc:
        ORCH.advance("CR-T", ex)
    assert exc.value.gate == "review"
    st = state(run)
    assert st["verify_rounds"] == 1 and ex.coder_calls == 2  # implement + 1 fix
    assert ex.baseline_calls == 1  # la linea base se mide una vez por run


def test_change_failures_still_escalate_at_the_cap(sandbox):  # noqa: F811
    run = sandbox()
    ex = Verifies(run_of(ONE_FAILED), baseline=run_of(PASS_TESTS))
    with pytest.raises(Blocked):
        drive(run, ex)
    st = state(run)
    assert st["status"] == "ESCALATED" and st["stop_reason"].startswith("verification FAIL")
    assert st["verification"]["cause"] == T.CHANGE


def test_a_broken_environment_stops_before_the_coder(sandbox):  # noqa: F811
    run = sandbox()
    ex = Verifies(run_of(PASS_TESTS), baseline=run_of(PASS_TESTS, NOT_FOUND))
    with pytest.raises(Blocked) as exc:
        drive(run, ex)
    assert "antes del Coder" in str(exc.value)
    st = state(run)
    assert st["status"] == "IMPLEMENT_PENDING" and st["blocked"]["cause"] == "verify_environment"
    assert ex.coder_calls == 0 and not (run / "05-coder-report.md").exists()
    saved = json.loads((run / ORCH.BASELINE_FILE).read_text(encoding="utf-8"))
    assert saved["usable"] is False
    # entorno arreglado: la linea base se repite y el Coder arranca
    ex.baseline = run_of(PASS_TESTS, res("pnpm test", 0))
    with pytest.raises(AwaitingHuman) as exc:
        ORCH.advance("CR-T", ex)
    assert exc.value.gate == "review"
    assert ex.baseline_calls == 2 and ex.coder_calls == 1


def test_the_plan_gate_still_guards_the_coder(sandbox):  # noqa: F811
    """La linea base corre en IMPLEMENT (tras el gate del plan), nunca antes."""
    run = sandbox()
    ex = Verifies(run_of(PASS_TESTS), baseline=run_of(PASS_TESTS))
    drive(run, ex, stop_at="plan")
    assert ex.baseline_calls == 0
    approve(run, "plan")
    with pytest.raises(AwaitingHuman):
        ORCH.advance("CR-T", ex)
    assert ex.baseline_calls == 1


def test_a_fix_round_without_code_changes_never_reaches_verification(sandbox):  # noqa: F811
    """CR-10: una ronda del Coder que solo leyo archivos gasto la ronda en silencio. Ahora
    no cierra: se le insiste y, si sigue sin cambios, el run se bloquea sin gastar
    verificacion ni rondas (finish_contract)."""
    from tests.factory.test_orchestrator import CoderWrites, _git_repo

    run = sandbox()
    _git_repo(run.parents[1])
    ex = CoderWrites("campusflow/service.py", "VALUE = 2\n", verify_fail=1)
    with pytest.raises(Blocked, match="no cerro la ronda"):
        drive(run, ex)  # implement cambia codigo; el fix (simulado) no toca nada
    kinds = [json.loads(line)["kind"] for line in
             (run / "activity.jsonl").read_text(encoding="utf-8").splitlines()]
    assert kinds.count("coder_retry") == ORCH.NO_CHANGE_RETRIES
    st = state(run)
    assert st["status"] == "IMPLEMENT_PENDING" and st["blocked"]["cause"] == "coder_incomplete"
    assert st["verify_rounds"] == 1 and ex._verify_calls == 1  # el fix no se verifico
    assert "PLAN: resuelto" in (run / "05-coder-report.md").read_text(encoding="utf-8")
