"""Cierre determinista de una ronda del Coder: finish_fix comprobado contra el diff.

CR-10: el Coder terminaba la ronda con texto ("sustituire las pruebas...") y la fabrica la
daba por hecha. Ahora cada ronda termina en uno de tres estados con transicion fija:
completa (pasa a verificacion), no pudo (bloqueo coder_unresolved con su motivo) o no
cerro (bloqueo coder_incomplete tras insistir), nunca "termino sin hacer nada y seguimos".
"""

from __future__ import annotations

import json
import subprocess

import pytest

from factory_app import finish_contract as F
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


# ---------------------------------------------------------------- herramienta
@pytest.fixture
def repo(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("A = 1\n")
    (tmp_path / "src" / "b.py").write_text("B = 1\n")
    for args in (["init", "-q"], ["add", "-A"],
                 ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, capture_output=True,
                          text=True).stdout.strip()
    return tmp_path, base


def _round(repo, required, cited=None):
    root, base = repo
    return F.Round(base=base, required=required, cited=cited or {}, root=root)


def test_outside_a_coder_round_the_tool_records_nothing():
    out = F.finish_fix(["RF-01: src/a.py"], [], "x")
    assert out["ok"] and "fuera de una ronda" in out["note"]


def test_a_resolved_finding_must_name_files_that_changed(repo):
    rnd = _round(repo, ["RF-01"])
    with F.expecting(rnd):
        out = F.finish_fix(["RF-01: src/a.py"], [], "arreglado")
    assert not out["ok"] and "src/a.py no cambio" in out["error"] and rnd.declared is None
    (repo[0] / "src" / "a.py").write_text("A = 2\n")
    with F.expecting(rnd):
        out = F.finish_fix(["RF-01: src/a.py"], [], "arreglado")
    assert out["ok"] and rnd.declared["resolved"] == {"RF-01": ["src/a.py"]}


def test_every_id_of_the_round_is_declared_once(repo):
    (repo[0] / "src" / "a.py").write_text("A = 2\n")
    rnd = _round(repo, ["RF-01", "RF-02"])
    with F.expecting(rnd):
        out = F.finish_fix(["RF-01: src/a.py"], [], "")
        assert not out["ok"] and "falta declarar RF-02" in out["error"]
        out = F.finish_fix(["RF-01: src/a.py", "RF-09: src/a.py"], ["RF-02: no se pudo x"], "")
        assert not out["ok"] and "RF-09 no es un id de esta ronda" in out["error"]
        out = F.finish_fix(["RF-01: src/a.py"], ["RF-01: duplicado aqui"], "")
        assert not out["ok"] and "dos veces" in out["error"]
        out = F.finish_fix(["RF-01 src/a.py"], [], "")
        assert not out["ok"] and "formato" in out["error"]
        out = F.finish_fix(["RF-01: src/a.py"], ["RF-02: falta"], "")
        assert not out["ok"] and "explica" in out["error"]
        out = F.finish_fix(["rf-01: ./src/a.py"], ["RF-02: requiere cambiar la API publica"], "")
    assert out["ok"] and rnd.declared["unresolved"] == {"RF-02": "requiere cambiar la API publica"}


def test_a_finding_that_cites_a_file_needs_a_change_there(repo):
    (repo[0] / "src" / "b.py").write_text("B = 2\n")
    rnd = _round(repo, ["RF-01"], cited={"RF-01": ["src/a.py", "docs/no-existe.md"]})
    with F.expecting(rnd):
        out = F.finish_fix(["RF-01: src/b.py"], [], "")
    assert not out["ok"] and "trata de src/a.py" in out["error"]


def test_only_the_plan_may_close_without_changes(repo):
    with F.expecting(rnd := _round(repo, [F.PLAN_ID])):
        assert F.finish_fix(["PLAN: no changes: el CR ya estaba cubierto por B"], [], "")["ok"]
    assert "sin cambios" in F.render(rnd.declared)
    with F.expecting(_round(repo, ["RF-01"])):
        out = F.finish_fix(["RF-01: no changes: ya estaba bien hecho"], [], "")
    assert not out["ok"] and "sin cambiar codigo" in out["error"]
    with F.expecting(_round(repo, [F.VERIFY_ID])):
        assert not F.finish_fix(["VERIFY: sin cambios: era flaky"], [], "")["ok"]


def test_round_ids_and_cited_paths():
    assert F.required_ids("") == ["PLAN"]
    assert F.required_ids("verification FAIL") == ["VERIFY"]
    assert F.required_ids("findings bloqueantes aceptados: RF-01, rf-03") == ["RF-01", "RF-03"]
    assert F.cited_paths("RF-01 | SHOULD FIX | tests/app.test.mjs:8 usa regex; js/app.js") == [
        "tests/app.test.mjs", "js/app.js"]


# ---------------------------------------------------------------- orquestador
def _events(run):
    return [json.loads(line) for line in
            (run / "activity.jsonl").read_text(encoding="utf-8").splitlines()]


class Reviewed(FakeExecutor):
    """Review con un finding que cita service.py; el fix lo controla `on_fix`."""

    def __init__(self, on_fix):
        super().__init__(review_report="# Review\n\nRF-01 | MUST FIX | campusflow/service.py:1 "
                         "valor incorrecto\nMUST FIX: 1\n")
        self.on_fix, self.fix_calls = on_fix, 0

    def run_agent(self, phase, context):
        if phase == "implement":
            work("campusflow/service.py").write_text("VALUE = 10\n")
        if phase == "fix":
            self.fix_calls += 1
            out = self.on_fix(self.fix_calls, context)
            if out is not None:
                return out
        return super().run_agent(phase, context)


def _to_fix(run, ex):
    _git_repo(run.parents[1])
    drive(run, ex, stop_at="review")
    decide(run, RF_01="ACCEPTED")
    approve(run, "review")


def test_a_coder_that_declares_unresolved_blocks_without_spending_rounds(sandbox):  # noqa: F811
    def cannot(n, context):
        assert "RF-01" in context["finish_contract"]
        F.finish_fix([], ["RF-01: el valor lo fija un servicio externo"], "no se pudo")
        return {"report": "# Fix\n\nNo pude."}

    run = sandbox()
    ex = Reviewed(cannot)
    _to_fix(run, ex)
    with pytest.raises(Blocked, match="no pudo resolver: RF-01: el valor lo fija"):
        ORCH.advance("CR-T", ex)
    st = state(run)
    assert st["blocked"]["cause"] == "coder_unresolved" and st["status"] == "IMPLEMENT_PENDING"
    assert ex.fix_calls == 1  # un cierre valido no se insiste
    assert st["review_rounds"] == 1 and ex._verify_calls == 1  # sin verificar el fix
    assert "NO resuelto" in (run / "11-fix-report.md").read_text(encoding="utf-8")


def test_touching_another_file_does_not_close_a_finding_about_service(sandbox):  # noqa: F811
    def elsewhere(n, context):
        work("tests/product/test_otro.py").write_text(f"def test_x():\n    assert {n}\n")
        F.finish_fix(["RF-01: tests/product/test_otro.py"], [], "x")
        return {"report": "# Fix\n"}

    run = sandbox()
    ex = Reviewed(elsewhere)
    _to_fix(run, ex)
    with pytest.raises(Blocked, match="trata de campusflow/service.py"):
        ORCH.advance("CR-T", ex)
    assert ex.fix_calls == 1 + ORCH.NO_CHANGE_RETRIES
    retries = [e for e in _events(run) if e["kind"] == "coder_retry"]
    assert retries and "campusflow/service.py" in " ".join(retries[0]["problems"])
    assert state(run)["blocked"]["cause"] == "coder_incomplete"


def test_avanzar_after_a_block_keeps_what_the_round_already_committed(sandbox):  # noqa: F811
    """El 1er intento corrige pero no cierra; tras el bloqueo, Avanzar repite la ronda y
    ese commit cuenta para el cierre (round_base sobrevive al bloqueo)."""
    calls = {"n": 0}

    def fixes_then_closes(n, context):
        calls["n"] += 1
        if calls["n"] == 1:
            work("campusflow/service.py").write_text("VALUE = 2\n")
        if calls["n"] <= 1 + ORCH.NO_CHANGE_RETRIES:
            return {"report": "# Fix\n\nListo (sin cerrar)."}
        F.finish_fix(["RF-01: campusflow/service.py"], [], "VALUE corregido")
        return {"report": "# Fix\n\nCerrado."}

    run = sandbox()
    ex = Reviewed(fixes_then_closes)
    _to_fix(run, ex)
    with pytest.raises(Blocked):
        ORCH.advance("CR-T", ex)
    assert state(run)["round_base"] and not state(run)["implement_inflight"]
    with pytest.raises(AwaitingHuman) as exc:
        ORCH.advance("CR-T", ex)  # Avanzar: misma ronda, cierra contra su commit
    assert exc.value.gate == "review"
    st = state(run)
    assert st["review_rounds"] == 1 and not st["round_base"]
    assert "RF-01: resuelto — campusflow/service.py" in (run / "11-fix-report.md").read_text(
        encoding="utf-8")
    assert (project().work_root("CR-T") / "campusflow" / "service.py").read_text() == "VALUE = 2\n"


def test_the_coder_prompt_names_the_ids_to_close(sandbox):  # noqa: F811
    seen = {}

    class Spy(FakeExecutor):
        def run_agent(self, phase, context):
            if phase in ("implement", "fix"):
                seen[phase] = context.get("finish_contract", "")
            return super().run_agent(phase, context)

    run = sandbox()
    _git_repo(run.parents[1])
    drive(run, Spy(), stop_at="review")
    assert "PLAN" in seen["implement"]
    assert "finish_contract" in ORCH.ADKExecutor._prompt("implement", {
        "change_id": "CR-T", "finish_contract": "Ids ...: PLAN"}).lower()
