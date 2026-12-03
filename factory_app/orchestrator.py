"""Orchestrator de la fábrica: convierte la pipeline declarativa del starter en un
motor con human gates BLOQUEANTES, evidencia numerada y trazabilidad.

Fases (cada `advance()` ejecuta UNA fase y persiste factory-state.json):
    intake -> gate:requirements -> plan -> gate:plan -> implement+test-analysis
    -> verification -> review+security -> gate:findings -> (fix -> re-verification
    -> re-review)* -> evidence -> gate:release -> READY FOR HUMAN MERGE

Reglas duras (AGENTS.md del curso):
    - Sin veredicto humano registrado, advance() se detiene: silence is never approval.
    - Una decision solo vale si se registro DESPUES de que el run se detuvo en ese gate
      (`awaiting_gate` + `gate_opened_at`): no hay pre-aprobaciones.
    - verification FAIL jamas llega a review (R4 del curso).
    - MAX_FIX_ROUNDS por tipo (verificacion / findings); al superarlo el run queda ESCALATED.
    - Ningun camino del motor produce merge: su estado maximo es READY FOR HUMAN MERGE.
      Integrar la rama del run en su rama de origen (COMPLETED) es una accion HUMANA y
      firmada (`services.complete_run` -> `integrate_run_branch`), nunca de un agente.
    - Los hallazgos se consumen por ronda: tras un fix, la nueva revision exige
      decisiones nuevas (no vale la decision anterior).

Ejecutores (la fabrica no depende del proveedor; capa LLM aislada):
    FakeExecutor: plantillas deterministas. CI/desarrollo sin API key, sin recursión.
    ADKExecutor:  LlmAgents del starter via google.adk.runners (Gemini real).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path

from . import activity, control, errors, finish_contract, review_contract, verify_triage
from .context import project, run_scope
from .project import Limits

# Tope por defecto (cada proyecto lo configura en [limits]).
MAX_FIX_ROUNDS = Limits().verify_rounds
PROMPT_FIELD_CAP = 12_000

TERMINAL = {"READY FOR HUMAN MERGE", "NOT READY", "ESCALATED", "COMPLETED"}
GATE_ORDER = ("requirements", "plan", "review", "release")


class AwaitingHuman(Exception):
    def __init__(self, change_id: str, gate: str, why: str):
        super().__init__(
            f"{change_id}: STOP en human gate '{gate}' — {why}. "
            "Registre la decision (Factory Studio o scripts/approve_gate.py / "
            "scripts/decide_findings.py) y reanude."
        )
        self.change_id, self.gate, self.why = change_id, gate, why


class Blocked(Exception):
    pass


class TransientModelError(Exception):
    """429/503 con reintentos agotados. El run queda en su ultimo checkpoint;
    reanudar repitiendo el mismo comando --adk (curso §20)."""


def _probe_failed(model: tuple[str, str] | None, phase: str, exc: BaseException) -> None:
    """La prueba del modelo dijo OK pero una fase real agoto la cuota: deja de valer."""
    if model is None:
        return
    from . import probe

    probe.record_runtime_failure(model[0], model[1], phase, exc)


def _is_transient(exc: BaseException) -> bool:
    """429/503/529...: ver `errors.is_transient` (auth / modelo inexistente NO lo son)."""
    return errors.is_transient(exc)


_RECO_RE = re.compile(
    r"^[\s>*_`#-]*RECOMMENDATION[\s*_`]*:[\s*_`]*(PROCEED|HUMAN_CLARIFICATION_REQUIRED)\b",
    re.I | re.M,
)


def final_text(parts) -> str:
    """Texto de la respuesta final: TODAS las partes de texto, sin los `thought` del modelo.

    Antes se tomaba solo `parts[-1]`: con respuestas en varias partes el reporte perdia
    el contenido y quedaba solo la linea RECOMMENDATION."""
    return "".join(p.text for p in parts if getattr(p, "text", None) and not p.thought)


# Fases cuyo avance depende de la linea RECOMMENDATION (las demas no la escriben).
RECOMMENDATION_PHASES = frozenset({"intake", "plan"})


def parse_recommendation(report: str) -> str:
    """Lee SOLO la linea `RECOMMENDATION: ...` (la ultima si hay varias).
    Devuelve PROCEED | HUMAN_CLARIFICATION_REQUIRED | EMPTY | MISSING: menciones sueltas
    de STOP o HUMAN_CLARIFICATION_REQUIRED en el cuerpo ya no deciden nada."""
    if not report.strip():
        return "EMPTY"
    hits = _RECO_RE.findall(report)
    return hits[-1].upper() if hits else "MISSING"


# Un reporte con menos texto que esto (sin contar la linea RECOMMENDATION) no es un reporte:
# p. ej. un plan que llega como "RECOMMENDATION: PROCEED" y nada mas.
MIN_REPORT_CHARS = 80


def report_body(report: str) -> str:
    """El reporte sin las lineas RECOMMENDATION."""
    return "\n".join(line for line in report.splitlines() if not _RECO_RE.search(line)).strip()


def assemble_report(final: str, said: list[str]) -> str:
    """Reporte de una fase ADK. Hay modelos que escriben el reporte junto a una llamada a
    tool y cierran solo con "RECOMMENDATION: ...": entonces vale todo el texto de la fase."""
    if len(report_body(final)) < MIN_REPORT_CHARS and len(said) > 1:
        return "\n\n".join(said)
    return final


def judge_report(report: str) -> str:
    """Recomendacion efectiva: un PROCEED sin contenido vale NO_CONTENT (el run se detiene en
    su gate humano en vez de pedir aprobar un artefacto vacio)."""
    reco = parse_recommendation(report)
    if reco == "PROCEED" and len(report_body(report)) < MIN_REPORT_CHARS:
        return "NO_CONTENT"
    return reco


def invalid_answer(reco: str | None) -> str:
    """Motivo legible de una respuesta del modelo que no sirve para avanzar."""
    if reco == "NO_CONTENT":
        return "el modelo devolvio solo la linea RECOMMENDATION, sin contenido"
    return f"respuesta del modelo sin RECOMMENDATION valida ({reco})"


VALID_RECOMMENDATIONS = frozenset({"PROCEED", "HUMAN_CLARIFICATION_REQUIRED"})
# Una respuesta que rompe el contrato (vacia, sin RECOMMENDATION, PROCEED sin contenido) es
# un fallo del MODELO, no del CR: se repite la fase con un recordatorio antes de detenerse.
# Antes abria el gate de requisitos como si el PO tuviera que aclarar algo y gastaba una de
# sus aclaraciones: con un modelo que a veces olvida la linea, el CR "pasaba al 3er intento"
# o escalaba por "aclaraciones agotadas" sin que nadie hubiera preguntado nada.
CONTRACT_RETRIES = 2
CONTRACT_REMINDER = (
    "Your previous answer for this phase broke the output contract ({why}). Answer again "
    "from scratch: the full report, and as its LAST line exactly `RECOMMENDATION: PROCEED` or "
    "`RECOMMENDATION: HUMAN_CLARIFICATION_REQUIRED`."
)


# Una ronda del Coder que termina SIN cambiar codigo (CR-10: "sustituire las pruebas..." y
# fin del turno) no cuenta como hecha: se le insiste en la misma fase antes de gastar
# verificacion, review y una ronda de fix en repetir el mismo resultado.
# La ronda solo cierra con finish_fix, comprobado contra el diff (finish_contract.py).
NO_CHANGE_RETRIES = 2
NO_CHANGE_REMINDER = (
    "Your previous turn in this phase did NOT close the round: {problems}. Describing what "
    "you will do does not change the code. Do it now: read what you need and call "
    "edit_product_file (one exact fragment per call) or write_product_file until the change "
    "is in place, then call finish_fix declaring every id of FINISH_CONTRACT. Your previous "
    "answer was:\n{previous}"
)
FINISH_CONTRACT = (
    "Ids this round must close with finish_fix: {ids}.\n"
    "resolved: \"ID: file1, file2\" (files you changed for it in THIS round); unresolved: "
    "\"ID: concrete reason\". {meaning}"
)
_FINISH_MEANING = {
    finish_contract.PLAN_ID: "PLAN = the approved plan of this Change Request.",
    finish_contract.VERIFY_ID: "VERIFY = the failing verification in VERIFICATION_SUMMARY.",
}


def run_with_contract(executor: AgentExecutor, run_dir: Path, phase: str, ctx: dict) -> dict:
    """Ejecuta una fase de RECOMMENDATION_PHASES; si la respuesta no cumple el contrato la
    repite hasta CONTRACT_RETRIES veces (sesion nueva + recordatorio en el prompt)."""
    out = executor.run_agent(phase, ctx)
    tries = 0
    while out.get("recommendation") not in VALID_RECOMMENDATIONS and tries < CONTRACT_RETRIES:
        tries += 1
        why = invalid_answer(out.get("recommendation"))
        activity.emit("answer_retry", run_dir, phase=phase, n=tries, cap=CONTRACT_RETRIES,
                      reason=why)
        control.check_pause(f"pausado durante {phase}")
        out = executor.run_agent(
            phase, {**ctx, "contract_reminder": CONTRACT_REMINDER.format(why=why)}
        )
    return out


def _contract_block(run_dir: Path, change_id: str, phase: str, reco: str | None) -> None:
    _block(
        run_dir, change_id, "model_contract",
        f"{phase}: {invalid_answer(reco)} en {CONTRACT_RETRIES + 1} respuestas seguidas. "
        "Es un fallo del modelo, no del Change Request: no se abrio ningun gate ni se gasto "
        "una aclaracion del PO. Pulsa Avanzar para repetir la fase o cambia el modelo del "
        "rol en Ajustes.",
        phase=phase,
    )


def _retry_hint_seconds(exc: BaseException) -> int | None:
    """Segundos que el proveedor pide esperar (p. ej. RetryInfo.retryDelay de genai); lo
    interpreta el driver que reconoce el formato."""
    return errors.retry_hint(exc)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _now_precise() -> str:
    """Marca con microsegundos: ordena 'gate abierto' vs 'decision registrada'."""
    return datetime.now(timezone.utc).isoformat()


def _parse_ts(value: object) -> datetime | None:
    try:
        ts = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _git(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=cwd or project().root, capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False,
    )


# ================================================================= ejecutores
class AgentExecutor(ABC):
    @abstractmethod
    def run_agent(self, phase: str, context: dict) -> dict: ...

    @abstractmethod
    def run_verification(self) -> dict: ...

    def run_baseline(self) -> dict | None:
        """Los comandos de verificacion ANTES del Coder (linea base del run). None = este
        ejecutor no la mide: los fallos de verificacion no se comparan con nada."""
        return None


class FakeExecutor(AgentExecutor):
    """Plantillas deterministas configurables para pruebas de comportamiento.

    ambiguous_cr:    si True, intake escala (E02).
    verify_fail:     numero de verificaciones iniciales que FALLAN (E03).
    review_report:   texto de la PRIMERA revision (p.ej. con "MUST FIX: 1 (RF-01)");
                     las revisiones posteriores quedan limpias (fix efectivo).
    baseline:        resultado de la linea base (None = sin linea base, como antes).
    """

    # re-review: el fake da veredictos como un Reviewer que cumple (False = no los da)
    auto_verdicts = True

    def __init__(self, ambiguous_cr: bool = False, verify_fail: int = 0, review_report: str = "",
                 baseline: dict | None = None):
        self.ambiguous_cr = ambiguous_cr
        self.verify_fail = verify_fail
        self.review_report = review_report
        self.baseline = baseline
        self.baseline_calls = 0
        self._verify_calls = 0
        self._review_calls = 0

    def run_baseline(self) -> dict | None:
        self.baseline_calls += 1
        return self.baseline

    def run_agent(self, phase: str, context: dict) -> dict:
        cid = context["change_id"]
        cr_text = context.get("cr_text", "")
        if phase == "intake":
            if not context.get("po_clarification") and (
                self.ambiguous_cr or re.search(r"intentionally ambiguous|ambigu", cr_text, re.I)
            ):
                return {
                    "recommendation": "HUMAN_CLARIFICATION_REQUIRED",
                    "report": f"# Intake {cid}\n\nSTOP: el CR no define politica; "
                    "requiere decision del Product Owner.\n\n"
                    "RECOMMENDATION: HUMAN_CLARIFICATION_REQUIRED\n",
                }
            return {
                "recommendation": "PROCEED",
                "report": f"# Intake {cid}\n\nACs identificados, "
                "sin ambiguedad bloqueante.\n\nRECOMMENDATION: PROCEED\n",
            }
        if phase == "review":
            self._review_calls += 1
            text = (
                self.review_report
                if (self._review_calls == 1 and self.review_report)
                else f"# Review {cid}\n\nMUST FIX: 0\nSHOULD FIX: 0\n"
            )
            return {"report": text}
        code = project().config.code
        src, tests = f"{code.source[0]}/service.py", f"{code.tests}/test_service.py"
        content = {
            "plan": (
                f"# Plan {cid}\n\n| task | files | tests |\n|---|---|---|\n"
                f"| T1 | {src} | {tests} |\n\n"
                "Verificacion: comandos de verify del proyecto.\n\nRECOMMENDATION: PROCEED\n"
            ),
            "implement": f"# Coder report {cid}\n\nfiles_changed: {src}\n",
            "test_analysis": f"# Test analysis {cid}\n\nboundary/negativos/regresion cubiertos.\n",
            "security": f"# Security {cid}\n\nHIGH: 0\nMEDIUM: 0\n",
            "fix": f"# Fix {cid}\n\nSolo findings autorizados corregidos.\n",
            "evidence": f"# Evidence {cid}\n",
        }
        if phase in ("implement", "fix"):
            self._finish_round()
        return {"report": content.get(phase, f"# {phase} {cid}\n"), "recommendation": "PROCEED"}

    @staticmethod
    def verdicts(rnd, report: str) -> dict | None:
        """Veredicto de un Reviewer que cumple: persiste lo que su reporte sigue listando;
        lo demas, resuelto con evidencia en un archivo que cambio. Sin cambios, ninguno."""
        rows = _row_severities(report)
        changed = sorted(rnd.changed)
        out = {}
        for fid in rnd.required:
            if rows.get(fid) in review_contract.OPEN_SEVERITIES:
                out[fid] = (review_contract.PERSISTS, "sigue listado en el reporte (fake)")
            elif changed:
                out[fid] = (review_contract.RESOLVED, f"{changed[0]}:1 corregido (fake)")
            else:
                return None
        return out

    @staticmethod
    def _finish_round() -> None:
        """Como un Coder que cumple: cierra con finish_fix declarando lo que de verdad cambio.
        Sin cambios solo puede cerrar el plan ("no changes" con motivo); un fix, nunca."""
        rnd = finish_contract.active_round()
        if rnd is None or rnd.root is None:
            return
        changed = sorted(finish_contract.changed_files(rnd.root, rnd.base))
        if changed:
            finish_contract.finish_fix(
                [f"{fid}: {', '.join(changed)}" for fid in rnd.required], [], "fake")
        elif rnd.required == [finish_contract.PLAN_ID]:
            finish_contract.finish_fix(
                ["PLAN: no changes: el codigo del fake ya cumple el plan"], [], "fake")

    def run_verification(self) -> dict:
        self._verify_calls += 1
        if self._verify_calls <= self.verify_fail:
            return {
                "ok": False,
                "results": [
                    {
                        "command": "pytest (fake)",
                        "kind": "pytest",
                        "returncode": 1,
                        "stdout": "2 failed, 10 passed",
                        "stderr": "",
                    }
                ],
            }
        return {
            "ok": True,
            "results": [
                {
                    "command": "pytest (fake)",
                    "kind": "pytest",
                    "returncode": 0,
                    "stdout": "12 passed in 0.10s",
                    "stderr": "",
                },
                {
                    "command": "ruff (fake)",
                    "kind": "ruff",
                    "returncode": 0,
                    "stdout": "All checks passed!",
                    "stderr": "",
                },
            ],
        }


class ADKExecutor(AgentExecutor):
    """Cada fase corre en una sesion ADK NUEVA, con contexto reconstruido desde
    artefactos/diff — nunca desde la conversacion de otro agente (independencia R5).
    Import perezoso: la fabrica funciona sin google-adk (modo fake)."""

    AGENT_FOR_PHASE = {
        "intake": "intake_agent",
        "plan": "planner_agent",
        "implement": "coder_agent",
        "test_analysis": "test_analyst_agent",
        "review": "reviewer_agent",
        "security": "security_agent",
        "fix": "coder_agent",
        "evidence": "evidence_agent",
    }

    def __init__(self, backoff_base: float = 3.0, max_retries: int = 5):
        self.backoff_base = backoff_base
        self.max_retries = max_retries
        self._request_retries = 0

    def run_agent(self, phase: str, context: dict) -> dict:
        import asyncio

        from google.adk.runners import InMemoryRunner
        from google.genai import types

        from . import agents as A
        from . import cli_sessions, loop_guard, request_retry
        from .tools import phase_reads, phase_writes, select_context

        # Instancia NUEVA por fase: sin padre, sin estado compartido con otras fases.
        agent = A.AGENT_FACTORIES[self.AGENT_FOR_PHASE[phase]]()
        settings = A.model_settings(A.ROLE_OF[agent.name])
        _record_model(context["change_id"], A.ROLE_OF[agent.name], settings)
        # Context engineering (§12): solo lo relevante, con manifiesto auditable en el run.
        context = {**context, "selected_context": select_context(context["change_id"])["text"]}
        prompt = self._prompt(phase, context)

        async def _run() -> str:
            runner = InMemoryRunner(agent=agent, app_name=f"factory_{phase}")
            try:
                session = await runner.session_service.create_session(
                    app_name=runner.app_name,
                    user_id=context["change_id"],
                    # lo leen los callbacks de auditoria (runs/<CR>/tool-calls.jsonl)
                    state={"change_id": context["change_id"], "phase": phase},
                )
                new_message = types.Content(role="user", parts=[types.Part(text=prompt)])
                text = ""
                said: list[str] = []  # todo el texto del modelo en la fase, no solo el final
                async for event in runner.run_async(
                    user_id=session.user_id, session_id=session.id, new_message=new_message
                ):
                    partial = getattr(event, "partial", False)
                    if partial or not (event.content and event.content.parts):
                        continue
                    piece = final_text(event.content.parts)
                    if piece.strip():
                        said.append(piece)
                    if event.is_final_response():
                        text = piece
                return assemble_report(text, said)
            finally:
                await cli_sessions.aclose()
                await runner.close()

        async def _guarded() -> str:
            # Pausa inmediata: la llamada en curso se cancela; la fase se repite al reanudar.
            task = asyncio.ensure_future(_run())
            while True:
                done, _pending = await asyncio.wait({task}, timeout=0.25)
                if done:
                    return task.result()
                if control.pause_requested():
                    task.cancel()
                    try:
                        await task
                    except BaseException:  # noqa: BLE001 - la cancelacion es lo esperado
                        pass
                    raise control.Paused(f"pausado durante {phase}")

        def _call() -> str:
            control.check_pause(f"pausado antes de {phase}")
            counter = request_retry.start_counting()
            try:
                # sesion de modelo nueva: no conoce ningun archivo aun; si la fase falla,
                # lo que escribio se deshace (el worktree vuelve a su punto de control)
                # claude_cli: la fase habla en la sesion del CLI de su rol en este CR
                with phase_reads(), phase_writes(), loop_guard.phase(), cli_sessions.bound(
                    project().run_dir(context["change_id"]), A.ROLE_OF[agent.name]
                ):
                    return asyncio.run(_guarded())
            finally:
                self._request_retries += counter[0]

        report = self._call_with_backoff(
            _call, phase, context["change_id"], model=(settings["provider"], settings["model"])
        )
        return {
            "report": report or f"# {phase} {context['change_id']} (respuesta vacía)",
            # vacia o sin linea RECOMMENDATION => el run escala (nunca PROCEED por defecto)
            "recommendation": judge_report(report or ""),
        }

    def _call_with_backoff(
        self, fn, phase: str, change_id: str, model: tuple[str, str] | None = None
    ):
        """§20: exponential backoff + jitter ante 429/503/high-demand.

        Reintentos quedan registrados en factory-state.json (metrica §19.1).
        Agotados los reintentos: TransientModelError; el run NO pierde checkpoint, y la
        prueba guardada del modelo (`model`) deja de decir OK: fallo en una fase real.
        """
        import random

        max_retries = self.max_retries
        attempt = 0
        self._request_retries = 0  # reintentos por peticion (request_retry) de esta fase
        while True:
            try:
                result = fn()
            except Exception as exc:
                if not _is_transient(exc):
                    raise
                hint = _retry_hint_seconds(exc)
                if hint is not None and hint > 600:
                    # cuota diaria: reintentar YA gastaria quota sin posibilidad;
                    # checkpoint intacto + mensaje con ventana de resume (§20)
                    self._record_retries(
                        change_id, phase, attempt + self._request_retries, exhausted=True
                    )
                    _probe_failed(model, phase, exc)
                    raise TransientModelError(
                        f"{phase}: cuota agotada; reintentar en ~{hint // 60} min O "
                        "cambiar el modelo en Ajustes (otro modelo o proveedor puede tener "
                        "una cuota distinta); run resumible"
                    ) from exc
                if attempt >= max_retries:
                    self._record_retries(
                        change_id, phase, attempt + self._request_retries, exhausted=True
                    )
                    _probe_failed(model, phase, exc)
                    raise TransientModelError(
                        f"{phase}: {max_retries} reintentos agotados; el run sigue en su "
                        "ultimo checkpoint — reanudar con la misma linea --adk"
                    ) from exc
                attempt += 1
                delay = self.backoff_base * (2 ** (attempt - 1)) + random.uniform(0, 2)
                print(f"  [llm] {phase}: transitorio ({type(exc).__name__}), "
                      f"intento {attempt}/{max_retries} en {delay:.1f}s")
                # visible en Studio: sin esto la fase parecia colgada mientras esperaba
                activity.emit(
                    "llm_retry", phase=phase, scope="phase", n=attempt, cap=max_retries,
                    delay_s=round(delay, 1), error=f"{type(exc).__name__}: {exc}"[:200],
                )
                control.sleep(delay)  # la pausa corta la espera
                continue
            # exito: los reintentos que costo tambien cuentan en la metrica (§19.1)
            self._record_retries(change_id, phase, attempt + self._request_retries, exhausted=False)
            return result

    @staticmethod
    def _record_retries(change_id: str, phase: str, n: int, exhausted: bool) -> None:
        """Persiste la metrica de rate-limit retries en factory-state.json. Una fase que sale
        bien borra la nota EXHAUSTED de un intento anterior (ya no describe el run)."""
        run_dir = project().run_dir(change_id)
        if not _state_path(run_dir).is_file():
            return
        current = json.loads(_state_path(run_dir).read_text(encoding="utf-8"))
        if n == 0 and not exhausted:
            if "EXHAUSTED" in str(current.get("last_llm_note", "")):
                _update_state(run_dir, last_llm_note=f"{phase}: reanudado sin reintentos")
            return
        prior = current.get("llm_retries", 0)
        _update_state(
            run_dir,
            llm_retries=prior + n,
            last_llm_note=f"{phase}: {n} backoff retries"
            + (" — EXHAUSTED (run resumable)" if exhausted else ""),
        )

    def run_verification(self) -> dict:
        from .tools import run_baseline_verification

        return run_baseline_verification()

    def run_baseline(self) -> dict | None:
        from .tools import run_verification_commands

        return run_verification_commands(baseline=True)

    @staticmethod
    def _prompt(phase: str, context: dict) -> str:
        bits = [f"Change ID: {context['change_id']}"]
        for key in (
            "contract_reminder",
            "cr_text",
            "po_clarification",
            "human_gate_notes",
            "selected_context",
            "intake_report",
            "implementation_plan",
            "git_diff",
            "verification_summary",
            "prior_findings",
            "accepted_blocking_findings",
            "finish_contract",
            "review_contract",
        ):
            if context.get(key):
                text = str(context[key])
                if len(text) > PROMPT_FIELD_CAP:  # truncado VISIBLE: el agente sabe que falta
                    text = (
                        text[:PROMPT_FIELD_CAP]
                        + f"\n...[TRUNCATED {len(text) - PROMPT_FIELD_CAP} chars; "
                        "use the read tools / inspect_git_diff for the rest]"
                    )
                bits.append(f"{key.upper()}:\n{text}")
        return "\n\n".join(bits)


PHASE_ROLE = {
    "intake": "intake",
    "plan": "planner",
    "implement": "coder",
    "fix": "coder",
    "test_analysis": "test_analyst",
    "review": "reviewer",
    "security": "security",
    "evidence": "evidence",
}


class _Tracked(AgentExecutor):
    """Envuelve al ejecutor real y deja en activity.jsonl quien trabaja en que y cuanto
    tarda (inicio/fin/error de cada fase y de la verificacion). No cambia resultados."""

    def __init__(self, inner: AgentExecutor, run_dir: Path):
        self.inner, self.run_dir = inner, run_dir

    def _who(self, phase: str) -> dict:
        role = PHASE_ROLE.get(phase, phase)
        if isinstance(self.inner, FakeExecutor):
            return {"role": role, "provider": "fake", "model": "simulación"}
        try:
            provider, model = project().config.agents.provider_model_for(role)
        except Exception:  # noqa: BLE001 - rol sin config: se muestra sin modelo
            provider, model = "", ""
        return {"role": role, "provider": provider, "model": model}

    def _timed(self, phase: str, who: dict, fn):
        import time

        activity.emit("phase_start", self.run_dir, phase=phase, **who)
        t0 = time.monotonic()
        try:
            out = fn()
        except control.Paused:
            raise  # la pausa la registra advance() como evento propio
        except BaseException as exc:
            activity.emit(
                "phase_error", self.run_dir, phase=phase, **who,
                duration_ms=int((time.monotonic() - t0) * 1000),
                message=f"{type(exc).__name__}: {exc}"[:300],
            )
            raise
        return out, int((time.monotonic() - t0) * 1000)

    def run_agent(self, phase: str, context: dict) -> dict:
        who = self._who(phase)
        out, ms = self._timed(phase, who, lambda: self.inner.run_agent(phase, context))
        # solo intake y plan deciden por su linea RECOMMENDATION; en las demas fases un
        # "MISSING" parecia una falta cuando la fase no la usa
        uses_reco = phase in RECOMMENDATION_PHASES and isinstance(out, dict)
        activity.emit(
            "phase_end", self.run_dir, phase=phase, **who, duration_ms=ms,
            recommendation=out.get("recommendation") if uses_reco else None,
        )
        return out

    def run_verification(self) -> dict:
        who = {"role": "verify"}
        out, ms = self._timed("verify", who, self.inner.run_verification)
        tests, failed, _ = parse_verification(out)
        activity.emit(
            "phase_end", self.run_dir, phase="verify", **who, duration_ms=ms,
            ok=bool(out.get("ok")), tests=tests, failed=failed,
        )
        return out

    def run_baseline(self) -> dict | None:
        # eventos propios (no phase_*): el diagrama no debe mostrar "Verificacion" antes
        # que el Coder; la linea base es un chequeo previo del entorno
        import time

        if (
            type(self.inner).run_baseline is FakeExecutor.run_baseline
            and getattr(self.inner, "baseline", None) is None
        ):
            return self.inner.run_baseline()  # simulacion sin linea base: nada que mostrar
        activity.emit("baseline_start", self.run_dir, role="verify")
        t0 = time.monotonic()
        out = self.inner.run_baseline()
        if out is not None:
            tests, failed, _ = parse_verification(out)
            activity.emit(
                "baseline_end", self.run_dir, role="verify", ok=bool(out.get("ok")),
                tests=tests, failed=failed, duration_ms=int((time.monotonic() - t0) * 1000),
            )
        return out


# ================================================================= estado
def _state_path(run_dir: Path) -> Path:
    return run_dir / "factory-state.json"


def _update_state(run_dir: Path, **kw) -> dict:
    state = json.loads(_state_path(run_dir).read_text(encoding="utf-8"))
    if "status" in kw and kw["status"] != state.get("status"):
        state.pop("blocked", None)  # el run salio de la fase bloqueada: el bloqueo ya no aplica
    state.update(kw)
    state.setdefault("transitions", []).append({"status": state["status"], "at": _now()})
    _state_path(run_dir).write_text(json.dumps(state, indent=2), encoding="utf-8")
    return state


def _record_model(change_id: str, role: str, settings: dict) -> None:
    """Evidencia: con que proveedor/modelo/temperatura corrio cada rol (sin transicion)."""
    run_dir = project().run_dir(change_id)
    path = _state_path(run_dir)
    if not path.is_file():
        return
    state = json.loads(path.read_text(encoding="utf-8"))
    state.setdefault("models", {})[role] = settings
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _set_fields(run_dir: Path, **kw) -> None:
    """Campos auxiliares del estado sin registrar una transicion."""
    path = _state_path(run_dir)
    if not path.is_file():
        return
    state = json.loads(path.read_text(encoding="utf-8"))
    state.update(kw)
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _worktree_head(change_id: str) -> str:
    wt = project().work_root(change_id)
    if not _has_git() or wt == project().root:
        return ""
    return _git(["rev-parse", "HEAD"], wt).stdout.strip()


def _record_pause(change_id: str, why: str) -> None:
    """Pausa: el estado queda en su checkpoint (*_PENDING). Si se corto el Coder, el
    worktree DEL RUN vuelve al commit de inicio de la fase (nunca el arbol del usuario)."""
    run_dir = project().run_dir(change_id)
    if not _state_path(run_dir).is_file():
        return
    state = _load_state(run_dir)
    reset = False
    head = state.get("phase_head")
    wt = project().work_root(change_id)
    if state.get("status") == "IMPLEMENT_PENDING" and head and wt != project().root:
        _git(["reset", "-q", "--hard", head], wt)
        _git(["clean", "-q", "-fd", "--", *_code_paths()], wt)
        reset = True
    state["paused"] = {"at": _now(), "status": state.get("status"), "reason": why,
                       "worktree_reset": reset}
    activity.emit("paused", run_dir, status=state.get("status"), reason=why,
                  worktree_reset=reset)
    state.setdefault("transitions", []).append(
        {"status": state.get("status"), "event": "PAUSED", "at": _now()})
    _state_path(run_dir).write_text(json.dumps(state, indent=2), encoding="utf-8")


def _resume_if_paused(change_id: str) -> None:
    run_dir = project().run_dir(change_id)
    if not _state_path(run_dir).is_file():
        return
    state = _load_state(run_dir)
    if not state.pop("paused", None):
        return
    activity.emit("resumed", run_dir, status=state.get("status"))
    state.setdefault("transitions", []).append(
        {"status": state.get("status"), "event": "RESUMED", "at": _now()})
    _state_path(run_dir).write_text(json.dumps(state, indent=2), encoding="utf-8")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _load_state(run_dir: Path) -> dict:
    return json.loads(_state_path(run_dir).read_text(encoding="utf-8"))


def _gate_decision(run_dir: Path, gate: str, state: dict) -> dict | None:
    """Decision humana VALIDA para `gate`: solo si la fabrica esta detenida en ese gate y
    la decision se registro DESPUES de abrirse (nunca pre-aprobaciones ni decisiones
    viejas de otra ronda). Lo demas se ignora: silence is never approval."""
    path = run_dir / f"human-{gate}-decision.json"
    if not path.is_file() or state.get("awaiting_gate") != gate:
        return None
    decision = json.loads(path.read_text(encoding="utf-8"))
    opened, recorded = (
        _parse_ts(state.get("gate_opened_at")),
        _parse_ts(decision.get("recorded_at")),
    )
    if opened is None or recorded is None or recorded < opened:
        return None
    return decision


def _open_gate(run_dir: Path, change_id: str, gate: str, why: str, state: dict, **kw) -> None:
    """Detiene el run en `gate`. La marca de apertura se conserva si ya estaba abierto
    (reanudar sin decision no invalida una decision registrada entre dos advance)."""
    if state.get("awaiting_gate") != gate:
        kw.update(awaiting_gate=gate, gate_opened_at=_now_precise())
        activity.emit(
            "gate_open", run_dir, gate=gate, reason=why,
            roles=project().config.gates.roles.get(gate, []),
        )
    if kw:
        _update_state(run_dir, **kw)
    raise AwaitingHuman(change_id, gate, why)


def _escalate(run_dir: Path, change_id: str, reason: str, **kw) -> dict:
    """ESCALATED + evidencia consolidada (factory-run.json, resumen, trazabilidad) para que
    un escalamiento tambien sea exportable y auditable."""
    kw.setdefault("awaiting_gate", "")
    activity.emit("escalated", run_dir, reason=reason, gate=kw.get("awaiting_gate") or None)
    state = _update_state(
        run_dir, status="ESCALATED", stop_reason=reason, escalated_at=_now(), **kw
    )
    _write_consolidated_evidence(change_id, state, run_dir)
    return state


# Causas de un bloqueo (run reanudable en su fase; NO es un problema del Change Request):
#   model_contract       el modelo no respondio con el contrato (sin RECOMMENDATION valida)
#   verify_environment   un comando de verificacion no pudo correr (entorno / config)
#   verify_preexisting   lo que falla ya fallaba antes del cambio (linea base del run)
#   coder_incomplete     el Coder no cerro la ronda con un finish_fix valido (sin cambios
#                        reales o archivos declarados que no cambiaron), tras insistirle
#   coder_unresolved     el Coder declaro ids que no pudo resolver, con su motivo
#   reviewer_incomplete  Reviewer/Security no dieron un veredicto valido de los findings
#                        corregidos en una re-review, tras insistirles
BLOCK_CAUSES = ("model_contract", "verify_environment", "verify_preexisting",
                "coder_incomplete", "coder_unresolved", "reviewer_incomplete")


def _block(run_dir: Path, change_id: str, cause: str, reason: str, phase: str,
           **kw) -> None:
    """Detiene el run SIN escalar: el estado queda en su fase (Avanzar la repite), no se
    gastan aclaraciones del PO, rondas de fix ni intentos. El motivo queda en el estado
    (Studio lo muestra aunque se reinicie) y en la actividad."""
    activity.emit("blocked", run_dir, phase=phase, cause=cause, reason=reason[:600])
    state = _load_state(run_dir)
    state.update(kw)
    state["blocked"] = {"cause": cause, "phase": phase, "reason": reason, "at": _now()}
    state.setdefault("transitions", []).append(
        {"status": state.get("status"), "event": "BLOCKED", "cause": cause, "at": _now()})
    _state_path(run_dir).write_text(json.dumps(state, indent=2), encoding="utf-8")
    raise Blocked(f"{change_id}: {reason}")


def _write_consolidated_evidence(change_id: str, state: dict, run_dir: Path) -> dict:
    run_json = build_factory_run(change_id, state, run_dir)
    (run_dir / "factory-run.json").write_text(json.dumps(run_json, indent=2), encoding="utf-8")
    (run_dir / "14-evidence-summary.md").write_text(
        build_evidence_summary(run_json, run_dir), encoding="utf-8"
    )
    (run_dir / "traceability.md").write_text(
        build_traceability(run_json, run_dir), encoding="utf-8"
    )
    return run_json


# Artefactos de decision humana con el nombre exacto del instructivo (§17). Los
# human-<gate>-decision.json internos siguen siendo la fuente que lee el motor.
GATE_ARTIFACT = {
    "requirements": "02-human-requirement-decision.md",
    "plan": "04-human-plan-approval.md",
}


def _write_gate_artifact(run_dir: Path, gate: str, decision: dict, extra: str = "") -> None:
    """Registro legible y auditable de una decision humana (quien, que, por que, cuando)."""
    name = GATE_ARTIFACT.get(gate)
    if name is None:
        return
    (run_dir / name).write_text(
        "\n".join(
            [
                f"# Human decision — gate {gate}",
                "",
                f"- Decision: **{decision.get('decision', '?')}**",
                f"- Recorded by: {decision.get('recorded_by', 'unknown')}",
                f"- Recorded at: {decision.get('recorded_at', 'unknown')}",
                f"- Reason: {decision.get('reason', '')}",
                "",
                extra,
            ]
        ),
        encoding="utf-8",
    )


def _signer(decision: dict) -> dict:
    """Quien firmo un gate y con que rol (un plan lo puede firmar un Product Owner)."""
    by = str(decision.get("recorded_by", ""))
    role = str(decision.get("role") or "")
    if not role and by.endswith(")") and "(" in by:
        role = by[by.rindex("(") + 1 : -1]
    return {"by": by, "role": role, "at": str(decision.get("recorded_at", ""))}


def signed_gates(run: dict) -> list[str]:
    """"plan: APPROVED por Tony (Product Owner)" por cada gate decidido, en orden."""
    gates = {"requirements": "product_owner", "plan": "tech_lead", "review": "reviewer",
             "release": "release_manager"}
    out = []
    for gate, key in gates.items():
        verdict = run["human_gates"].get(key, "PENDING")
        signer = (run.get("gate_signers") or {}).get(gate)
        out.append(f"{gate}: {verdict}" + (f" por {signer['by']}" if signer and signer.get("by")
                                           else ""))
    return out


def _apply_gate_decision(
    run_dir: Path, change_id: str, gate: str, decision: dict, state: dict
) -> dict:
    """Consume la decision: cierra el gate y la registra en human_gates.
    REJECTED/DEFERRED escalan (requirements, plan, review); no hay continuacion automatica."""
    _write_gate_artifact(run_dir, gate, decision)
    activity.emit(
        "gate_decision", run_dir, gate=gate, decision=decision["decision"],
        by=decision.get("recorded_by"),
    )
    gates = {**state["human_gates"], gate: decision["decision"]}
    signers = {**state.get("gate_signers", {}), gate: _signer(decision)}
    if decision["decision"] in {"APPROVED", "MODIFIED"}:
        notes = dict(state.get("gate_notes", {}))
        reason = str(decision.get("reason") or "").strip()
        if reason:  # lo que el humano decidio al firmar: lo leen las fases siguientes
            notes[gate] = {"decision": decision["decision"],
                           "by": str(decision.get("recorded_by", "")), "reason": reason}
        return _update_state(run_dir, awaiting_gate="", human_gates=gates, gate_signers=signers,
                             gate_notes=notes)
    _escalate(run_dir, change_id, f"gate {gate}: {decision['decision']}", human_gates=gates,
              gate_signers=signers)
    raise AwaitingHuman(change_id, gate, f"decision {decision['decision']}: intervenga un humano")


def human_gate_notes(run_dir: Path, gates: tuple[str, ...] = ("requirements", "plan")) -> str:
    """Motivos de los gates ya firmados (APPROVED/MODIFIED), para las fases que siguen.
    Un MODIFIED sin esto no cambiaba nada: el planner y el Coder nunca veian el motivo."""
    notes = _load_state(run_dir).get("gate_notes", {})
    lines = [
        f"- gate {gate}: {n['decision']} por {n.get('by') or '?'}: {n['reason']}"
        for gate in gates
        if (n := notes.get(gate))
    ]
    return "\n".join(lines)


def _archive(run_dir: Path, name: str, round_no: int) -> None:
    src = run_dir / name
    if src.is_file():
        stem, dot, ext = name.rpartition(".")
        src.rename(run_dir / f"{stem}-round{round_no}{dot}{ext}")


# Decisiones que cierran un finding del Human Reviewer: no pasan a la ronda siguiente.
CLOSED_VERDICTS = frozenset({"RESOLVED", "REJECTED"})
_HR_ROW_RE = re.compile(r"^(HR-\d{2,}) \|")


def _latest_findings_decisions(run_dir: Path) -> dict[str, str]:
    """finding id -> decision de la ronda archivada mas reciente."""
    def round_of(path: Path) -> int:
        m = re.search(r"-round(\d+)\.json$", path.name)
        return int(m.group(1)) if m else -1

    paths = sorted(run_dir.glob("human-findings-decisions-round*.json"), key=round_of)
    if not paths:
        return {}
    try:
        data = json.loads(paths[-1].read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {d["finding_id"]: d.get("decision") for d in data.get("decisions", [])}


def _carry_human_findings(run_dir: Path, change_id: str, round_no: int) -> None:
    """Los HR sin cerrar (DEFERRED, ACCEPTED, MODIFIED) siguen en el 08b de la ronda nueva:
    asi se pueden clasificar aunque el Reviewer no los vuelva a mencionar. Los RESOLVED y
    REJECTED quedan solo en el archivo de su ronda."""
    stem, _, ext = HUMAN_FINDINGS.rpartition(".")
    archived = run_dir / f"{stem}-round{round_no}.{ext}"
    if not archived.is_file():
        return
    decided = _latest_findings_decisions(run_dir)
    rows = [
        line for line in archived.read_text(encoding="utf-8").splitlines()
        if (m := _HR_ROW_RE.match(line)) and decided.get(m.group(1)) not in CLOSED_VERDICTS
    ]
    if rows:
        (run_dir / HUMAN_FINDINGS).write_text(
            f"# Findings del Human Reviewer — {change_id}\n\n"
            "Formato del Reviewer: id | severidad | AC | archivo | evidencia.\n\n"
            "Pendientes de rondas anteriores (sin RESOLVED/REJECTED):\n\n"
            + "\n".join(rows) + "\n",
            encoding="utf-8",
        )


def _try_resume_escalation(run_dir: Path, state: dict) -> dict | None:
    """Un ESCALATED por ambiguedad (intake/planner) se reanuda SOLO cuando el humano
    registra una decision APPROVED/MODIFIED POSTERIOR al escalamiento (curso §11.3:
    STOP hasta recibir decision humana). Rechazos de gate (`gate ...`) no se reanudan.

    La aclaracion SOLO reanuda: se archiva y el intake/plan regenerados vuelven a pasar
    por su gate con una decision nueva (nadie aprueba un artefacto que no vio)."""
    reason = str(state.get("stop_reason", ""))
    resume = {"intake:": ("requirements", "INTAKE_PENDING"), "planner:": ("plan", "PLAN_PENDING")}
    for prefix, (gate, target) in resume.items():
        if not reason.startswith(prefix):
            continue
        decision = _gate_decision(run_dir, gate, state)
        if decision and decision.get("decision") in {"APPROVED", "MODIFIED"}:
            n = len(list(run_dir.glob(f"human-{gate}-decision-clarification*.json")))
            (run_dir / f"human-{gate}-decision.json").rename(
                run_dir / f"human-{gate}-decision-clarification{n or ''}.json"
            )
            # acumuladas: el agente ve TODAS las respuestas del PO, no solo la ultima
            history = [*state.get("po_clarifications", [])]
            history.append(
                {
                    "n": len(history) + 1,
                    "gate": gate,
                    "reason": str(decision.get("reason", ""))[:2000],
                    "by": str(decision.get("recorded_by", "")),
                    "at": str(decision.get("recorded_at", "")),
                }
            )
            return _update_state(
                run_dir,
                status=target,
                stop_reason="",
                awaiting_gate="",
                planned=False,
                po_clarifications=history,
                po_clarification=render_clarifications(history),
            )
    return None


def render_clarifications(history: list[dict]) -> str:
    """Texto para el prompt: todas las aclaraciones del PO, numeradas y en orden."""
    if not history:
        return ""
    lines = ["Cumulative Product Owner answers (already decided: do not ask these again):"]
    for c in history:
        who = " · ".join(x for x in (c.get("gate", ""), c.get("by", ""), c.get("at", "")) if x)
        lines.append(f"{c.get('n', '?')}. [{who}] {c.get('reason', '')}")
    return "\n".join(lines)


def _clarifications_exhausted(state: dict) -> str | None:
    """Tope de aclaraciones del PO por intento: al agotarse el run escala SIN gate abierto
    (no se reanuda; se edita el CR con Reintentar)."""
    used = len(state.get("po_clarifications", []))
    cap = project().config.limits.clarification_rounds
    if used >= cap:
        return (
            f"aclaraciones agotadas ({used}/{cap}): divide o reescribe el CR y usa Reintentar"
        )
    return None


def _code_paths() -> list[str]:
    return list(project().config.code.writable)


def _commit_product_changes(change_id: str, message: str) -> str:
    """Git evidence: comitea cambios de producto SOLO en la rama del run, dentro de su
    worktree (el arbol del usuario nunca recibe commits de la fabrica).

    Sin repo git o sin worktree del run => no comitea (nunca en la rama base: regla dura).
    Autoria 'Agentic Software Factory': commit de maquina que espera review humano.
    Retorna hash corto o ''.
    """
    p = project()
    wt = p.worktree(change_id)
    if not (wt / ".git").exists():
        return ""
    branch = p.branch(change_id)
    if _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip() != branch:
        return ""  # fuera de la rama del run no se comitea
    for path in _code_paths():
        if (wt / path).exists():
            _git(["add", "--", path], wt)
    if _git(["diff", "--cached", "--quiet"], wt).returncode == 0:
        return ""
    msg = f"factory({change_id}): {message}"
    r = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Agentic Software Factory",
            "-c",
            "user.email=factory@local",
            "commit",
            "-q",
            "-m",
            msg,
        ],
        cwd=wt,
        capture_output=True,
        text=True,
        check=False,
    )
    if r.returncode != 0:
        return ""
    return _git(["rev-parse", "--short", "HEAD"], wt).stdout.strip()


def _git_evidence(commit: str, state: dict, rng: str) -> str:
    if not commit:
        return ""
    stat = _git(["diff", rng, "--stat"]).stdout
    return (
        f"\n\n## Git evidence\n\n- commit: `{commit}` (rama {state.get('branch')}, "
        f"diff {rng})\n```text\n{stat}```\n"
    )


def _last_verification_file(run_dir: Path) -> str:
    return (
        "12-re-verification.txt"
        if (run_dir / "12-re-verification.txt").is_file()
        else "07-verification.txt"
    )


def _has_git() -> bool:
    return _git(["rev-parse", "--verify", "HEAD"]).returncode == 0


def _ensure_worktree(change_id: str) -> Path:
    """Worktree del run en <worktrees>/<CR> sobre la rama del run (lo recrea si se borro)."""
    p = project()
    wt, branch = p.worktree(change_id), p.branch(change_id)
    if (wt / ".git").exists():
        return wt
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git(["worktree", "prune"])
    r = _git(["worktree", "add", "-q", str(wt), branch])
    if r.returncode != 0:
        raise Blocked(f"{change_id}: no se pudo crear el worktree {wt}: {r.stderr.strip()}")
    return wt


def _create_run_branch(change_id: str, state: dict) -> dict:
    """Crea la rama del run desde HEAD (sin tocar el arbol del usuario) y su worktree, y
    guarda la base: todos los diffs del run son <base_commit>...<rama del run>."""
    p = project()
    branch = p.branch(change_id)
    if not _has_git():
        return {"branch": branch}
    # rama de origen: donde el humano trabajaba al crear el run (ahi vuelve el trabajo al
    # completarlo); en detached HEAD, la rama base configurada
    source = state.get("source_branch") or (
        _git(["branch", "--show-current"]).stdout.strip() or p.config.git.base_branch
    )
    if _git(["rev-parse", "--verify", branch]).returncode != 0:
        base = _git(["rev-parse", "HEAD"]).stdout.strip()
        r = _git(["branch", branch, base])
        if r.returncode != 0:
            raise Blocked(f"{change_id}: no se pudo crear {branch}: {r.stderr.strip()}")
    else:
        base = state.get("base_commit") or _git(["merge-base", "HEAD", branch]).stdout.strip()
    wt = _ensure_worktree(change_id)
    return {
        "branch": branch,
        "base_commit": base,
        "source_branch": source,
        "worktree": wt.relative_to(p.root).as_posix(),
    }


def _prepare_branch(change_id: str, state: dict, require_clean: bool) -> None:
    """Deja listo el worktree del run antes de que un agente lo lea o escriba.
    require_clean: cambios sin commitear en el codigo DEL WORKTREE bloquean el run (el
    commit de maquina nunca se lleva trabajo ajeno al plan). El arbol del usuario no se
    mira ni se toca: el humano puede seguir editando su rama."""
    if not _has_git():
        return
    wt = _ensure_worktree(change_id)
    if require_clean:
        dirty = _git(["status", "--porcelain", "--", *_code_paths()], wt).stdout
        if dirty.strip():
            raise Blocked(
                f"{change_id}: hay cambios sin commitear en el worktree del run "
                f"({', '.join(_code_paths())}):\n{dirty.rstrip()}\nComitealos o descartalos "
                "en el worktree y reanuda; la fabrica no los mezcla con el trabajo del Coder."
            )
    branch = state.get("branch") or project().branch(change_id)
    if _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip() != branch:
        r = _git(["checkout", "-q", branch], wt)
        if r.returncode != 0:
            raise Blocked(f"{change_id}: no se pudo cambiar a {branch}: {r.stderr.strip()}")


def remove_worktree(change_id: str) -> bool:
    """Accion EXPLICITA del humano: borra el worktree del run (la rama queda intacta)."""
    wt = project().worktree(change_id)
    if not wt.exists():
        return False
    r = _git(["worktree", "remove", "--force", str(wt)])
    if r.returncode != 0:
        raise Blocked(f"{change_id}: no se pudo borrar el worktree: {r.stderr.strip()}")
    return True


def _checked_out_at(branch: str) -> list[Path]:
    """Carpetas (raiz o worktrees) que tienen `branch` en checkout."""
    out, current = [], None
    for line in _git(["worktree", "list", "--porcelain"]).stdout.splitlines():
        if line.startswith("worktree "):
            current = Path(line[len("worktree "):])
        elif line == f"branch refs/heads/{branch}" and current is not None:
            out.append(current.resolve())
    return out


def integrate_run_branch(change_id: str, target: str, message: str) -> dict:
    """Accion HUMANA (Completar): `git merge --no-ff <rama del run>` en `target`.

    - `target` en checkout en la raiz del proyecto: merge ahi; exige que no haya cambios
      sin commitear en archivos versionados (no se mezcla trabajo a medias del humano).
    - `target` en checkout en otro worktree: se rechaza (es de otra persona/sesion).
    - `target` sin checkout: worktree temporal, merge y se quita.
    Conflicto => `merge --abort` y Blocked con los archivos; nada cambia. Exito => se quita
    el worktree del run y se borra su rama con `branch -d` (seguro: ya esta integrada).
    """
    p = project()
    branch = p.branch(change_id)
    if _git(["rev-parse", "--verify", f"refs/heads/{branch}"]).returncode != 0:
        raise Blocked(f"{change_id}: no existe la rama {branch}")
    if _git(["rev-parse", "--verify", f"refs/heads/{target}"]).returncode != 0:
        raise Blocked(f"{change_id}: no existe la rama de origen {target}")
    wt = p.worktree(change_id)
    if (wt / ".git").exists():
        dirty = _git(["status", "--porcelain", "--untracked-files=no"], wt).stdout.strip()
        if dirty:
            raise Blocked(
                f"{change_id}: el worktree del run tiene cambios sin commitear:\n{dirty}\n"
                "Comitealos o descartalos antes de completar."
            )
    places = _checked_out_at(target)
    root = p.root.resolve()
    temp: Path | None = None
    if root in places:
        cwd = root
        dirty = _git(["status", "--porcelain", "--untracked-files=no"], cwd).stdout.strip()
        if dirty:
            raise Blocked(
                f"{change_id}: tu rama {target} tiene cambios sin commitear:\n{dirty}\n"
                "Comitealos o guardalos (git stash) y vuelve a completar."
            )
    elif places:
        raise Blocked(
            f"{change_id}: la rama {target} esta en checkout en {places[0]}; completa desde "
            "ahi o libera esa rama."
        )
    else:
        temp = p.worktrees_dir / f"_complete-{change_id}"
        temp.parent.mkdir(parents=True, exist_ok=True)
        _git(["worktree", "prune"])
        r = _git(["worktree", "add", "-q", str(temp), target])
        if r.returncode != 0:
            raise Blocked(f"{change_id}: no se pudo preparar {target}: {r.stderr.strip()}")
        cwd = temp
    try:
        ahead = _git(["rev-list", "--count", f"{target}..{branch}"], cwd).stdout.strip()
        if ahead == "0":  # nada nuevo en la rama del run (ya integrada o sin cambios)
            r, merge_commit = None, ""
        else:
            r = _git(["merge", "--no-ff", "--no-edit", "-m", message, branch], cwd)
        if r is not None and r.returncode != 0:
            conflicts = _git(["diff", "--name-only", "--diff-filter=U"], cwd).stdout.split()
            _git(["merge", "--abort"], cwd)
            detail = ", ".join(conflicts) if conflicts else (r.stderr or r.stdout).strip()
            raise Blocked(
                f"{change_id}: el merge en {target} tiene conflictos ({detail}); no se "
                "cambio nada. Resuelvelos a mano (git merge " + branch + ") o actualiza la "
                "rama del run."
            )
        if r is not None:
            merge_commit = _git(["rev-parse", "HEAD"], cwd).stdout.strip()
    finally:
        if temp is not None:
            _git(["worktree", "remove", "--force", str(temp)])
            _git(["worktree", "prune"])
    worktree_removed = remove_worktree(change_id)
    _git(["worktree", "prune"])
    deleted = _git(["branch", "-d", branch]).returncode == 0
    return {
        "target_branch": target,
        "merge_commit": merge_commit,
        "worktree_removed": worktree_removed,
        "branch_deleted": deleted,
    }


def archive_run_branch(change_id: str, attempt: int) -> str | None:
    """Reintentar: quita el worktree del intento y renombra su rama a
    `<rama>-intento<N>` (se CONSERVA para revisarla; nunca se borra ni se mergea).
    Devuelve la rama archivada, o None si el intento no llego a crear rama."""
    if not _has_git():
        return None
    branch = project().branch(change_id)
    if _git(["rev-parse", "--verify", f"refs/heads/{branch}"]).returncode != 0:
        remove_worktree(change_id)
        return None
    remove_worktree(change_id)
    _git(["worktree", "prune"])
    n = attempt
    while _git(["rev-parse", "--verify", f"refs/heads/{branch}-intento{n}"]).returncode == 0:
        n += 1
    target = f"{branch}-intento{n}"
    r = _git(["branch", "-m", branch, target])
    if r.returncode != 0:
        raise Blocked(f"{change_id}: no se pudo archivar la rama {branch}: {r.stderr.strip()}")
    return target


# ================================================================= reanudar desde el gate
# Escalados por agotar rondas DESPUES del gate del plan: requisitos y plan siguen firmados y
# valen; lo que fallo fue la implementacion. Reanudar es como una pausa larga: el MISMO intento
# vuelve a la implementacion con rondas nuevas, sin rehacer intake ni gates ya firmados.
# (Reintentar sigue siendo para cuando el CR cambia: intento nuevo y todos los gates.)
RESUMABLE_STOPS = ("verification FAIL tras", "findings bloqueantes aceptados tras")
RESUME_DIR = "reanudaciones"
# Lo que sigue valiendo al descartar el codigo: CR, intake, plan, sus firmas y la linea base.
_KEEP_ON_RESET = (
    "00-", "01-", "02-", "03-", "04-", "human-requirements-decision", "human-plan-decision",
)
_KEEP_FILES = {"factory-state.json", "activity.jsonl", "tool-calls.jsonl",
               "context-manifest.json", "06b-baseline-verification.json",  # BASELINE_FILE
               "cli-sessions.json"}
# Roles que trabajan DESPUES del gate del plan: al reanudar empiezan con sesion del CLI nueva.
# CR-10: la sesion del Coder (19 llamadas) recordaba "app.js es PLACEHOLDER, no puedo
# completarlo" y siguio negandose a escribir aun con el archivo ya restaurado.
_RESUME_FRESH_ROLES = ("coder", "test_analyst", "reviewer", "security", "evidence")


def resume_point(state: dict) -> dict | None:
    """Desde donde se puede reanudar un run escalado sin intento nuevo (None = no se puede).
    `damaged`: archivos que la rama del run dejo rotos (relleno o casi vacios)."""
    if state.get("status") != "ESCALATED" or state.get("awaiting_gate"):
        return None
    reason = str(state.get("stop_reason") or "")
    if not reason.startswith(RESUMABLE_STOPS):
        return None
    gates = state.get("human_gates") or {}
    if any(gates.get(g) not in {"APPROVED", "MODIFIED"} for g in ("requirements", "plan")):
        return None
    return {"gate": "plan", "reason": reason, "damaged": damaged_files(state)}


MAX_DAMAGE_SCAN = 200


def damaged_files(state: dict) -> list[dict]:
    """Archivos que la rama del run tiene como relleno ('PLACEHOLDER') o casi vacios respecto
    al commit base. CR-10: un fix escribio 'PLACEHOLDER' sobre js/app.js; el Coder ya no podia
    ver el original y cada ronda (tambien tras reanudar) terminaba sin cambios."""
    from .tools import degenerate_content  # import diferido: tools no depende del motor

    base, branch = state.get("base_commit"), state.get("branch")
    if not base or not branch or not _has_git():
        return []
    r = _git(["diff", "--name-status", "--no-renames", "--diff-filter=AM", base, branch])
    if r.returncode != 0:
        return []
    out: list[dict] = []
    for line in r.stdout.splitlines()[:MAX_DAMAGE_SCAN]:
        status, _, path = line.partition("\t")
        new = _git(["show", f"{branch}:{path}"])
        if new.returncode != 0:
            continue
        old = _git(["show", f"{base}:{path}"]).stdout if status == "M" else None
        why = degenerate_content(old, new.stdout)
        if why:
            out.append({"path": path, "why": why, "added": status == "A"})
    return out


def _restore_damaged(change_id: str, damaged: list[dict], base: str) -> str:
    """Devuelve los archivos rotos a su version del commit base (los agregados rotos se
    quitan) y lo comitea en la rama del run. Retorna el commit corto o ''."""
    wt = _ensure_worktree(change_id)
    for d in damaged:
        if d["added"]:
            _git(["rm", "-q", "-f", "--", d["path"]], wt)
        else:
            _git(["checkout", base, "--", d["path"]], wt)
    return _commit_product_changes(
        change_id, "restaurar archivos rotos desde el commit base: "
        + ", ".join(d["path"] for d in damaged))


def _archive_branch_tip(change_id: str, state: dict, n: int) -> str | None:
    """Guarda la rama del run como `<rama>-reanudacion<n>` y la devuelve a su commit base
    (nada se borra: los commits del intento quedan en la rama archivada)."""
    base = state.get("base_commit")
    branch = state.get("branch") or project().branch(change_id)
    if not _has_git() or not base:
        return None
    if _git(["rev-parse", "--verify", f"refs/heads/{branch}"]).returncode != 0:
        return None
    k = n
    while _git(["rev-parse", "--verify", f"refs/heads/{branch}-reanudacion{k}"]).returncode == 0:
        k += 1
    saved = f"{branch}-reanudacion{k}"
    r = _git(["branch", saved, branch])
    if r.returncode != 0:
        raise Blocked(f"{change_id}: no se pudo guardar la rama {branch}: {r.stderr.strip()}")
    wt = _ensure_worktree(change_id)
    _git(["reset", "-q", "--hard", base], wt)
    _git(["clean", "-q", "-fd", "--", *_code_paths()], wt)
    return saved


def resume_from_gate(change_id: str, reason: str, recorded_by: str, role: str,
                     reset_code: bool) -> dict:
    """Reanuda un run ESCALATED desde el ultimo gate firmado que sigue valido (el del plan).

    reset_code=False: conserva el codigo y vuelve a VERIFICAR con rondas de fix nuevas (los
        fallos van al Coder como siempre).
    reset_code=True: guarda la rama del run, la devuelve al commit base y archiva los
        artefactos de la implementacion en `reanudaciones/<n>/`; el Coder implementa el plan
        aprobado desde cero (gates de review y release vuelven a PENDING)."""
    change_id = change_id.strip().upper()
    with run_scope(change_id):
        run_dir = project().run_dir(change_id)
        state = _load_state(run_dir)
        point = resume_point(state)
        if point is None:
            raise Blocked(
                f"{change_id}: solo se reanuda un run escalado por rondas agotadas despues del "
                "gate del plan; para cambiar el CR usa Reintentar"
            )
        resumes = list(state.get("resumes") or [])
        n = len(resumes) + 1
        archive = run_dir / RESUME_DIR / str(n)
        saved_branch = None
        restored: list[str] = []
        restore_commit = ""
        if not reset_code and point["damaged"]:
            # conservar el codigo NO incluye conservar archivos rotos: el Coder no puede
            # rehacer lo que ya no ve, asi que vuelven a su version del commit base
            restore_commit = _restore_damaged(change_id, point["damaged"],
                                              state["base_commit"])
            restored = [d["path"] for d in point["damaged"]]
        if reset_code:
            saved_branch = _archive_branch_tip(change_id, state, n)
            archive.mkdir(parents=True, exist_ok=True)
            for item in sorted(run_dir.iterdir()):
                if item.is_dir() or item.name in _KEEP_FILES or item.name.startswith(
                    _KEEP_ON_RESET
                ):
                    continue
                shutil.move(str(item), str(archive / item.name))
        now = _now()
        entry = {
            "n": n, "from_gate": point["gate"], "stop_reason": point["reason"],
            "by": recorded_by, "role": role, "reason": reason, "at": now,
            "reset_code": reset_code, "saved_branch": saved_branch, "restored": restored,
            "archive": archive.relative_to(project().root).as_posix() if reset_code else None,
        }
        # escalado por rondas de review: lo aceptado en el gate sigue valiendo y va al Coder
        # con rondas nuevas (sin esto se volvia a verificar y el gate reabria con el reporte
        # viejo: el Reviewer no corria y el fix aceptado nunca llegaba al Coder)
        pending_fix = None if reset_code else state.get("pending_fix")
        fields: dict = {
            "status": "IMPLEMENT_PENDING" if reset_code else "VERIFY_PENDING",
            "stop_reason": "", "escalated_at": "", "awaiting_gate": "",
            "verify_rounds": 0, "verify_streak": 0, "review_rounds": 0,
            "implement_inflight": "", "round_base": "", "pending_fix": None,
            "resumes": [*resumes, entry],
            # lo que siga se revisa de nuevo: nunca se reabre el gate con un reporte viejo
            "reviewed_round": None, "resolved_by_review": [],
        }
        if reset_code:
            not_run = initial_results()
            fields.update(
                iterations=0, fix_reason="", fix_details="", last_fix_reason="",
                fixed_findings=[], last_commit="", reviewed_round=None, evidence="",
                human_gates={**state["human_gates"], "review": "PENDING", "release": "PENDING"},
                gate_signers={k: v for k, v in (state.get("gate_signers") or {}).items()
                              if k in ("requirements", "plan")},
                **not_run,
            )
        state.update(fields)
        state.pop("blocked", None)
        state.setdefault("transitions", []).append(
            {"status": state["status"], "event": "RESUMED_FROM_GATE", "gate": point["gate"],
             "at": now})
        _state_path(run_dir).write_text(json.dumps(state, indent=2), encoding="utf-8")
        from . import cli_sessions  # import diferido, como en ADKExecutor

        for role in _RESUME_FRESH_ROLES:
            cli_sessions.drop(run_dir, role)  # contexto limpio: lo vigente esta en artefactos
        (run_dir / f"00-reanudacion-{n}.md").write_text(
            "\n".join([
                f"# Reanudacion {n} — {change_id} (desde el gate {point['gate']})",
                "",
                f"- Decidido por: {recorded_by}",
                f"- Fecha: {now}",
                f"- Motivo: {reason}",
                f"- Escalado que se reanuda: {point['reason']}",
                "- Codigo: " + ("descartado; el Coder implementa el plan aprobado desde el "
                                "commit base" if reset_code else
                                "se conserva; el Coder corrige los findings aceptados ("
                                + ", ".join(pending_fix["blocking"]) + ") con rondas nuevas"
                                if pending_fix else "se conserva; se vuelve a "
                                "verificar con rondas de fix nuevas"),
                *([f"- Archivos rotos restaurados desde el commit base: {', '.join(restored)}"
                   + (f" (commit {restore_commit})" if restore_commit else "")]
                  if restored else []),
                *([f"- Rama guardada: {saved_branch}"] if saved_branch else []),
                *([f"- Artefactos anteriores: {entry['archive']}"] if reset_code else []),
                "",
                "> Mismo intento: requisitos y plan siguen firmados. No es un intento nuevo.",
                "",
            ]),
            encoding="utf-8",
        )
        activity.emit("resumed_from_gate", run_dir, gate=point["gate"], by=recorded_by,
                      reason=reason, status=state["status"], n=n, restored=restored,
                      kept_code=not reset_code)
        if pending_fix:
            state = _start_review_fix(run_dir, state, pending_fix, 0,
                                      project().config.limits.review_rounds)
        return state


def initial_results() -> dict:
    """Resultados de verificacion/review/security sin correr (mismo shape que start_run)."""
    return {
        "verification": {"status": "NOT_RUN", "tests": 0, "failed": 0, "lint": "NOT_RUN"},
        "review": {"status": "NOT_RUN", "must_fix": 0, "should_fix": 0},
        "security": {"status": "NOT_RUN", "high": 0, "medium": 0},
    }


def _diff_range(state: dict) -> str:
    base = state.get("base_commit") or project().config.git.base_branch
    return f"{base}...{state.get('branch') or 'HEAD'}"


def _run_diff_range(run_dir: Path) -> str:
    return _diff_range(_load_state(run_dir) if _state_path(run_dir).is_file() else {})


# ================================================================= linea base de verificacion
BASELINE_FILE = "06b-baseline-verification.json"


def _baseline_key(state: dict) -> dict:
    """La linea base vale para esta base del run y estos comandos (si cambian, se repite)."""
    return {
        "base_commit": state.get("base_commit", ""),
        "commands": [c.label() for c in project().config.verify.commands],
    }


def _load_baseline(run_dir: Path, state: dict) -> dict | None:
    """Resultado de la linea base vigente (None: no se midio o ya no corresponde)."""
    path = run_dir / BASELINE_FILE
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if data.get("key") != _baseline_key(state) or not data.get("usable"):
        return None
    return data.get("result")


def _preflight_verification(change_id: str, run_dir: Path, state: dict,
                            executor: AgentExecutor) -> None:
    """Corre la verificacion en el worktree del run ANTES del Coder (una vez por base).

    - Un comando que no puede correr (entorno/config) bloquea aqui: el Coder no se gasta en
      un entorno roto y el run no cae despues en rondas de fix imposibles.
    - Fallos reales previos (tests que ya fallaban) no bloquean: quedan como linea base para
      no culpar al cambio por ellos en la verificacion."""
    if _load_baseline(run_dir, state) is not None:
        return
    v = executor.run_baseline()
    if v is None:
        return
    tri = verify_triage.triage(v, None)
    env = [f for f in tri["failures"] if f["cause"] == verify_triage.ENVIRONMENT]
    preexisting = [f for f in tri["failures"] if f["cause"] != verify_triage.ENVIRONMENT]
    (run_dir / BASELINE_FILE).write_text(
        json.dumps({"key": _baseline_key(state), "at": _now(), "usable": not env,
                    "result": v, "triage": tri}, indent=2),
        encoding="utf-8",
    )
    if env:
        _block(
            run_dir, change_id, "verify_environment",
            "los comandos de verificacion no pueden correr en el worktree del run (chequeo "
            "previo, antes del Coder):\n" + verify_triage.describe(tri, verify_triage.ENVIRONMENT)
            + "\nNo es un fallo del Change Request y el Coder no se ejecuto. Corrige el entorno "
            "o los comandos (Ajustes > Verificacion) y pulsa Avanzar.",
            phase="implement",
        )
    if preexisting:
        _set_fields(run_dir, baseline_failures=[f["command"] for f in preexisting])
        activity.emit("baseline_warning", run_dir,
                      reason="ya fallaban antes del cambio: "
                      + ", ".join(str(f["command"]) for f in preexisting))


REVIEW_CONTRACT = (
    "Findings the last fix round was sent to correct. Give ONE verdict for each with "
    "finish_review after reading the changed code: {ids}."
)
REVIEW_REMINDER = (
    "Your previous answer for this re-review did NOT close it: {problems}. Read the changed "
    "code (inspect_git_diff / read tools), call finish_review with one verdict per id of "
    "REVIEW_CONTRACT (\"ID: RESOLVED: file:line evidence\" or \"ID: PERSISTS: why\"), then "
    "write your full report. Your previous answer was:\n{previous}"
)


def _run_review_phase(executor: AgentExecutor, run_dir: Path, change_id: str, phase: str,
                      ctx: dict, ids: list[str], changed: set[str]) -> tuple[dict, dict | None]:
    """Reviewer / Security. En una re-review con findings corregidos (`ids`), la fase solo
    cierra con un finish_review valido (review_contract.py); si no, se le insiste y al final
    el run se bloquea (reviewer_incomplete) sin abrir el gate."""
    if not ids:
        return executor.run_agent(phase, ctx), None
    rnd = review_contract.ReviewRound(required=ids, changed=changed)
    ctx = {**ctx, "review_contract": REVIEW_CONTRACT.format(ids=", ".join(ids))}
    run_ctx, tries = ctx, 0
    inner = getattr(executor, "inner", executor)
    while True:
        with review_contract.expecting(rnd):
            out = executor.run_agent(phase, run_ctx)
        report = str(out.get("report") or "")
        if rnd.declared is None and isinstance(inner, FakeExecutor) and inner.auto_verdicts:
            rnd.declared = FakeExecutor.verdicts(rnd, report)
        problems = review_contract.problems(rnd.declared, rnd, report)
        if not problems:
            return out, rnd.declared
        who = "el Reviewer" if phase == "review" else "Security"
        if tries >= NO_CHANGE_RETRIES:
            _block(
                run_dir, change_id, "reviewer_incomplete",
                f"{who} no cerro la re-review tras {tries + 1} intentos: "
                + "; ".join(problems) + ". El gate no se abre con un reporte que no juzga el "
                "fix: Avanzar repite la re-review.",
                phase=phase,
            )
        tries += 1
        activity.emit("reviewer_retry", run_dir, phase=phase, n=tries, cap=NO_CHANGE_RETRIES,
                      problems=problems[:4])
        control.check_pause(f"pausado durante {phase}")
        rnd.declared, rnd.rejected = None, []
        run_ctx = {**ctx, "contract_reminder": REVIEW_REMINDER.format(
            problems="; ".join(problems), previous=report[-1500:])}


def _start_review_fix(run_dir: Path, state: dict, fix: dict, done_rounds: int,
                      cap: int) -> dict:
    """Manda al Coder los findings bloqueantes aceptados en el gate review (ronda `fix`)."""
    rounds = fix["round"]
    _archive(run_dir, "human-review-decision.json", rounds)
    _archive(run_dir, "human-findings-decisions.json", rounds)
    activity.emit("fix_round", run_dir, fix="review", n=done_rounds + 1, cap=cap,
                  findings=fix["blocking"])
    return _update_state(
        run_dir,
        status="IMPLEMENT_PENDING",
        iterations=rounds + 1,
        review_rounds=done_rounds + 1,
        fix_reason=fix["reason"],
        fix_details=fix["details"],
        fix_cited=fix.get("cited") or {},
        last_fix_reason=fix["reason"],
        pending_fix=None,
        # los que pasaron por un Coder Fix: los unicos que luego pueden ser RESOLVED
        fixed_findings=sorted(set(state.get("fixed_findings") or []) | set(fix["blocking"])),
    )


def _recover_interrupted_implement(change_id: str, run_dir: Path, state: dict) -> None:
    """Una fase del Coder/Test Analyst que empezo y no termino (proceso cortado, Studio
    reiniciado, error del modelo agotado) dejaba escrituras a medias en el worktree y cada
    Avanzar se bloqueaba por 'cambios sin commitear'. Como en la pausa, el worktree DEL RUN
    vuelve al commit de inicio de esa fase y la fase se repite entera."""
    head = state.get("implement_inflight")
    wt = project().work_root(change_id)
    if not head or not _has_git() or wt == project().root or not (wt / ".git").exists():
        return
    dirty = _git(["status", "--porcelain", "--", *_code_paths()], wt).stdout.strip()
    moved = _git(["rev-parse", "HEAD"], wt).stdout.strip() != head
    if not dirty and not moved:
        return
    _git(["reset", "-q", "--hard", head], wt)
    _git(["clean", "-q", "-fd", "--", *_code_paths()], wt)
    activity.emit("phase_recovered", run_dir, phase="fix" if state.get("fix_reason")
                  else "implement", head=head[:12], discarded=bool(dirty), rolled_back=moved)
    state.setdefault("transitions", []).append(
        {"status": state.get("status"), "event": "INTERRUPTED_PHASE_RECOVERED", "at": _now()})
    _set_fields(run_dir, transitions=state["transitions"])


def _verify_block(run_dir: Path, change_id: str, tri: dict, **kw) -> None:
    if tri["cause"] == verify_triage.ENVIRONMENT:
        cause, head = "verify_environment", (
            "verificacion bloqueada por el entorno o la configuracion de los comandos:"
        )
        tail = ("Corrige el entorno o los comandos (Ajustes > Verificacion) y pulsa Avanzar: "
                "se repite solo la verificacion.")
    else:
        cause, head = "verify_preexisting", (
            "lo que falla ya fallaba antes del cambio (linea base del run):"
        )
        tail = ("Arregla esos fallos en el worktree del run o ajusta los comandos de "
                "verificacion y pulsa Avanzar: se repite solo la verificacion.")
    _block(
        run_dir, change_id, cause,
        f"{head}\n{verify_triage.describe(tri)}\nNo es un fallo del Change Request: no gasta "
        f"rondas de fix ni intentos. {tail}",
        phase="verify", **kw,
    )


# ================================================================= avance
def advance(change_id: str, executor: AgentExecutor | None = None) -> dict:
    """Avanza el run hasta el siguiente gate o estado terminal, en el proyecto activo.
    Durante el avance el run queda activo: las tools trabajan en SU worktree."""
    change_id = change_id.strip().upper()
    with run_scope(change_id):
        run_dir = project().run_dir(change_id)
        _resume_if_paused(change_id)
        tracked = _Tracked(executor or FakeExecutor(), run_dir)
        with activity.track(run_dir):
            try:
                state = _advance(change_id, tracked)
            except control.Paused as exc:
                _record_pause(change_id, str(exc))
                raise
        if state.get("status") in {"READY FOR HUMAN MERGE", "NOT READY"}:
            activity.emit("done", run_dir, status=state["status"])
        return state


def _advance(change_id: str, executor: AgentExecutor) -> dict:
    run_dir = project().run_dir(change_id)
    limits = project().config.limits
    if not _state_path(run_dir).is_file():
        raise SystemExit(
            f"No existe run {change_id}. Ejecute: python scripts/start_run.py {change_id}"
        )
    state = json.loads(_state_path(run_dir).read_text(encoding="utf-8"))
    status = state["status"]
    if status == "ESCALATED":
        state = _try_resume_escalation(run_dir, state) or state
        status = state["status"]
    if status in TERMINAL:
        return state
    # checkpoint: cada fase empieza aqui con el estado persistido (pausa entre fases)
    control.check_pause(f"pausado en {status}")
    cr_text = _read(run_dir / "00-change-request.md")
    clarification = state.get("po_clarification", "")

    # ---- 1 INTAKE
    if status == "INTAKE_PENDING":
        out = run_with_contract(
            executor, run_dir, "intake",
            {"change_id": change_id, "cr_text": cr_text, "po_clarification": clarification},
        )
        (run_dir / "01-intake-report.md").write_text(out["report"], encoding="utf-8")
        reco = out.get("recommendation")
        if reco not in VALID_RECOMMENDATIONS:
            _contract_block(run_dir, change_id, "intake", reco)
        if reco != "PROCEED":
            why = "requiere clarificacion del Product Owner"
            exhausted = _clarifications_exhausted(state)
            if exhausted:
                _escalate(run_dir, change_id, f"{exhausted} (intake: {why})")
                raise Blocked(f"{change_id}: {exhausted} -> ESCALATED")
            _escalate(
                run_dir,
                change_id,
                f"intake: {why}",
                awaiting_gate="requirements",
                gate_opened_at=_now_precise(),
            )
            raise AwaitingHuman(
                change_id, "requirements", f"intake: {why}; resuelva con approve_gate requirements"
            )
        state = _update_state(run_dir, status="REQUIREMENTS_GATE")
        return _advance(change_id, executor)

    # ---- 1b gate requirements (intake ya hecho: no se repite al reanudar)
    if status == "REQUIREMENTS_GATE":
        decision = _gate_decision(run_dir, "requirements", state)
        if decision is None:
            _open_gate(
                run_dir, change_id, "requirements", "el PO debe validar interpretación/alcance",
                state,
            )
        state = _apply_gate_decision(run_dir, change_id, "requirements", decision, state)
        _update_state(run_dir, status="PLAN_PENDING", planned=False)
        return _advance(change_id, executor)

    # ---- 2 PLANNER + gate plan (el Coder bloqueado hasta APPROVED)
    if status == "PLAN_PENDING":
        # El plan se genera UNA vez: al reanudar tras la decision NO se regenera
        # (el Tech Lead aprobo ESTE plan, no uno nuevo).
        if not state.get("planned"):
            out = run_with_contract(
                executor, run_dir, "plan",
                {
                    "change_id": change_id,
                    "cr_text": cr_text,
                    "intake_report": _read(run_dir / "01-intake-report.md"),
                    "po_clarification": clarification,
                    "human_gate_notes": human_gate_notes(run_dir, ("requirements",)),
                },
            )
            (run_dir / "03-implementation-plan.md").write_text(out["report"], encoding="utf-8")
            reco = out.get("recommendation")
            if reco not in VALID_RECOMMENDATIONS:
                _contract_block(run_dir, change_id, "plan", reco)
            if reco != "PROCEED":
                why = "ambiguedad residual"
                exhausted = _clarifications_exhausted(state)
                if exhausted:
                    _escalate(run_dir, change_id, f"{exhausted} (planner: {why})")
                    raise Blocked(f"{change_id}: {exhausted} -> ESCALATED")
                _escalate(
                    run_dir,
                    change_id,
                    f"planner: {why}",
                    awaiting_gate="plan",
                    gate_opened_at=_now_precise(),
                )
                raise AwaitingHuman(change_id, "plan", f"planner: {why}")
            state = _update_state(run_dir, planned=True)
        decision = _gate_decision(run_dir, "plan", state)
        if decision is None:
            _open_gate(
                run_dir, change_id, "plan", "el Coder permanece BLOQUEADO hasta plan APPROVED",
                state,
            )
        state = _apply_gate_decision(run_dir, change_id, "plan", decision, state)
        _update_state(run_dir, status="IMPLEMENT_PENDING", **_create_run_branch(change_id, state))
        return _advance(change_id, executor)

    # ---- 3 CODER + TEST ANALYST
    if status == "IMPLEMENT_PENDING":
        fix_reason = state.get("fix_reason", "")
        ctx = {
            "change_id": change_id,
            "cr_text": cr_text,
            "implementation_plan": _read(run_dir / "03-implementation-plan.md"),
            "human_gate_notes": human_gate_notes(run_dir),
            # el Coder Fix recibe QUE corregir, no solo los ids
            "accepted_blocking_findings": (
                fix_reason + "\n\n" + state.get("fix_details", "") if fix_reason else ""
            ),
            "verification_summary": (
                _read(run_dir / _last_verification_file(run_dir))
                if fix_reason == "verification FAIL"
                else ""
            ),
        }
        _recover_interrupted_implement(change_id, run_dir, state)
        _prepare_branch(change_id, state, require_clean=True)
        # punto de retorno si se pausa o se corta a media fase (se descartan escrituras
        # parciales); `implement_inflight` marca que la fase empezo y no termino
        head = _worktree_head(change_id)
        # `round_base`: inicio de la RONDA (sobrevive a un bloqueo coder_*: lo ya comiteado
        # en un intento anterior de la misma ronda cuenta para su cierre)
        round_base = state.get("round_base") or head
        _set_fields(run_dir, phase_head=head, implement_inflight=head, round_base=round_base)
        if not fix_reason:
            # antes de gastar al Coder: ¿los comandos de verificacion corren aqui?
            _preflight_verification(change_id, run_dir, state, executor)
        rng = _diff_range(state)
        phase = "fix" if fix_reason else "implement"
        target = "11-fix-report.md" if fix_reason else "05-coder-report.md"
        message = "apply accepted findings" if fix_reason else "implement approved plan"
        in_worktree = _has_git() and project().work_root(change_id) != project().root
        ids = finish_contract.required_ids(fix_reason)
        rnd = finish_contract.Round(
            base=round_base, required=ids, cited=state.get("fix_cited") or {},
            root=project().work_root(change_id),
        )
        ctx["finish_contract"] = FINISH_CONTRACT.format(
            ids=", ".join(ids), meaning=" ".join(_FINISH_MEANING.get(i, "") for i in ids).strip())
        commit, problems, tries = "", [], 0
        while True:
            if tries:
                activity.emit("coder_retry", run_dir, phase=phase, n=tries,
                              cap=NO_CHANGE_RETRIES, problems=problems[:4])
                control.check_pause(f"pausado durante {phase}")
                previous = str(out.get("report") or "")[-1500:]
                rnd.declared, rnd.rejected = None, []
                run_ctx = {**ctx, "contract_reminder": NO_CHANGE_REMINDER.format(
                    problems="; ".join(problems), previous=previous)}
            else:
                run_ctx = ctx
            with finish_contract.expecting(rnd):
                out = executor.run_agent(phase, run_ctx)
            commit = _commit_product_changes(change_id, message) or commit
            if not in_worktree:
                break  # sin worktree git no hay diff contra que comprobar el cierre
            problems = finish_contract.problems(
                rnd.declared, rnd, finish_contract.changed_files(rnd.root, round_base))
            if not problems or tries >= NO_CHANGE_RETRIES:
                break
            tries += 1
        (run_dir / target).write_text(
            out["report"] + finish_contract.render(rnd.declared)
            + _git_evidence(commit, state, rng), encoding="utf-8"
        )
        if in_worktree and problems:
            _block(
                run_dir, change_id, "coder_incomplete",
                f"el Coder no cerro la ronda ({phase}) tras {tries + 1} intentos: "
                + "; ".join(problems) + ". No avanza a verificacion ni gasta rondas: "
                "Avanzar repite la ronda (lo ya comiteado en ella se conserva).",
                phase=phase, implement_inflight="",
            )
        if in_worktree and rnd.declared and rnd.declared["unresolved"]:
            _block(
                run_dir, change_id, "coder_unresolved",
                "el Coder declaro que no pudo resolver: " + "; ".join(
                    f"{fid}: {why}" for fid, why in rnd.declared["unresolved"].items())
                + ". No avanza a verificacion ni gasta rondas: Avanzar repite la ronda "
                "(lo ya comiteado en ella se conserva).",
                phase=phase, implement_inflight="",
            )
        last = commit
        if not fix_reason:
            out2 = executor.run_agent(
                "test_analysis",
                {
                    "change_id": change_id,
                    "cr_text": cr_text,
                    "implementation_plan": ctx["implementation_plan"],
                    "human_gate_notes": ctx["human_gate_notes"],
                    "git_diff": _git(["diff", rng]).stdout,
                },
            )
            # los tests del analista tambien se comitean: el arbol vuelve a quedar limpio
            test_commit = _commit_product_changes(change_id, "add test analyst tests")
            (run_dir / "06-test-analysis.md").write_text(
                out2["report"] + _git_evidence(test_commit, state, rng), encoding="utf-8"
            )
            last = test_commit or commit
        _update_state(
            run_dir,
            status="VERIFY_PENDING",
            fix_reason="",
            fix_details="",
            last_commit=last or state.get("last_commit", ""),
            implement_inflight="",
            round_base="",
        )
        return _advance(change_id, executor)

    # ---- 4 VERIFICATION determinista (FAIL nunca llega a review)
    if status == "VERIFY_PENDING":
        v = executor.run_verification()
        integrity = check_test_integrity(state)
        if integrity is not None:  # guardia determinista: nadie debilita tests existentes
            v = {
                "ok": bool(v.get("ok")) and integrity["returncode"] == 0,
                "results": [*v.get("results", []), integrity],
            }
        round_no = state.get("iterations", 0)
        tri = verify_triage.triage(v, _load_baseline(run_dir, state)) if not v.get("ok") else None
        if tri is not None:
            v = {**v, "triage": tri}
        (
            run_dir / "07-verification.txt" if round_no == 0 else run_dir / "12-re-verification.txt"
        ).write_text(json.dumps(v, indent=2), encoding="utf-8")
        tests, failed, lint = parse_verification(v)
        verdict = "PASS" if v.get("ok") else "FAIL"
        ver = {"status": verdict, "tests": tests, "failed": failed, "lint": lint,
               **({"cause": tri["cause"]} if tri else {})}
        if tri is not None and tri["cause"] in (verify_triage.ENVIRONMENT,
                                                verify_triage.PREEXISTING):
            # no es un fallo del cambio: el Coder no puede arreglarlo y no gasta rondas
            _verify_block(run_dir, change_id, tri, verification=ver)
        if verdict == "FAIL":
            verify_rounds = state.get("verify_rounds", 0)  # total del run (evidencia)
            # el tope es por racha de fallos: un fallo NUEVO (p. ej. tras un fix de review)
            # tiene sus propias rondas, no las que se gastaron en otro fallo ya resuelto
            streak = state.get("verify_streak", verify_rounds)
            if streak >= limits.verify_rounds:
                _escalate(
                    run_dir,
                    change_id,
                    f"verification FAIL tras {streak} rondas de fix "
                    f"(tope {limits.verify_rounds})",
                    verification=ver,
                )
                raise Blocked(f"{change_id}: verification FAIL persistente -> ESCALATED a humano")
            activity.emit("fix_round", run_dir, fix="verify", n=streak + 1,
                          cap=limits.verify_rounds)
            _update_state(
                run_dir,
                status="IMPLEMENT_PENDING",
                iterations=round_no + 1,
                verify_rounds=verify_rounds + 1,
                verify_streak=streak + 1,
                verification=ver,
                fix_reason="verification FAIL",
            )
            return _advance(change_id, executor)
        _update_state(run_dir, status="REVIEW_PENDING", verification=ver, verify_streak=0)
        return _advance(change_id, executor)

    # ---- 5 REVIEWER + SECURITY independientes + gate findings
    if status == "REVIEW_PENDING":
        rounds = state.get("iterations", 0)
        # Los reportes se generan UNA vez por ronda: al reanudar tras la decision humana
        # NO se re-ejecutan (el humano clasifico ESTOS findings, no unos nuevos).
        fresh = not (
            state.get("reviewed_round") == rounds and (run_dir / "08-review-report.md").is_file()
        )
        if fresh:
            prior_findings = ""
            re_review = (run_dir / "08-review-report.md").is_file()
            if re_review:  # re-review: conservar la ronda anterior, no sobrescribirla
                prior_findings = (
                    "\n".join(finding_reports(run_dir))
                    + "\nFIX AUTORIZADO: "
                    + str(state.get("last_fix_reason", ""))
                )
            _prepare_branch(change_id, state, require_clean=False)
            diff = _git(["diff", _diff_range(state)]).stdout
            review_ctx = {
                "change_id": change_id,
                "cr_text": cr_text,
                "implementation_plan": _read(run_dir / "03-implementation-plan.md"),
                "human_gate_notes": human_gate_notes(run_dir),
                "git_diff": diff,
                "verification_summary": _read(run_dir / _last_verification_file(run_dir)),
                "prior_findings": prior_findings,
            }
            # re-review: cada finding que el fix mando corregir necesita veredicto verificable
            judged = re_review and _has_git()
            changed = set(_git(["diff", "--name-only", _diff_range(state)]).stdout.split())
            last_fix = str(state.get("last_fix_reason", ""))
            review, review_verdicts = _run_review_phase(
                executor, run_dir, change_id, "review", review_ctx,
                review_contract.fixed_ids(last_fix, "review") if judged else [], changed,
            )  # sesion propia
            sec, sec_verdicts = _run_review_phase(
                executor, run_dir, change_id, "security",
                {
                    "change_id": change_id,
                    "cr_text": cr_text,
                    "git_diff": diff,
                    "prior_findings": prior_findings,
                },
                review_contract.fixed_ids(last_fix, "security") if judged else [], changed,
            )  # sesion propia distinta
            if re_review:  # conservar la ronda anterior antes de escribir la nueva
                n = len(list(run_dir.glob("08-review-report-round*.md")))
                _archive(run_dir, "08-review-report.md", n)
                _archive(run_dir, "09-security-report.md", n)
                _archive(run_dir, HUMAN_FINDINGS, n)
                _carry_human_findings(run_dir, change_id, n)
            review_text = review["report"] + review_contract.render(review_verdicts)
            (run_dir / "08-review-report.md").write_text(review_text, encoding="utf-8")
            from .scanners import run_security_scans

            activity.emit("scan_start", run_dir, phase="security", role="security")
            scans = run_security_scans(
                project().work_root(change_id), project().semgrep_targets()
            )
            activity.emit(
                "scan_end", run_dir, phase="security", role="security",
                blocked=bool(scans["blocked"]),
                degraded=scans["degraded_scanners"] or None,
            )
            scan_rows = [
                f"{f['id']} | HIGH | - | {f.get('file')}:{f.get('line')} | "
                f"{f.get('rule')} ({scan['scanner']})"
                for scan in scans["scans"]
                for f in scan.get("findings", [])
                if f.get("id")
            ]
            (run_dir / "09-security-report.md").write_text(
                sec["report"]
                + review_contract.render(sec_verdicts)
                + "\n\n## Hallazgos HIGH de escaner (clasificables en el gate review)\n\n"
                + ("\n".join(scan_rows) if scan_rows else "ninguno")
                + f"\n\nDegradados: {', '.join(scans['degraded_scanners']) or 'ninguno'}"
                + "\n\n## Escaneos deterministas\n\n```json\n"
                + json.dumps(scans, indent=2)
                + "\n```\n",
                encoding="utf-8",
            )
            if re_review:
                (run_dir / "13-re-review.md").write_text(
                    f"# Re-review — {change_id} (ronda {rounds})\n\n"
                    "Reviewer y Security re-chequean los findings autorizados y buscan "
                    "regresiones/riesgos nuevos introducidos por el fix.\n\n"
                    "## Reviewer\n\n" + review_text + "\n\n## Security\n\n"
                    + sec["report"] + review_contract.render(sec_verdicts) + "\n",
                    encoding="utf-8",
                )
            counts = count_findings(review["report"] + "\n" + sec["report"])
            review_status = "PASS" if counts["must_fix"] == 0 else "CHANGES_REQUESTED"
            security_status = "BLOCKED" if (counts["high"] > 0 or scans["blocked"]) else "PASS"
            # resuelto por veredicto verificado (RESOLVED contra el diff) y que ningun reporte
            # de esta ronda sigue listando abierto: queda CERRADO, no vuelve a clasificarse
            open_rows = {**_row_severities(review["report"]), **_row_severities(sec["report"])}
            resolved = sorted(
                fid for verdicts in (review_verdicts, sec_verdicts) if verdicts
                for fid, (status_, _why) in verdicts.items()
                if status_ == review_contract.RESOLVED
                and open_rows.get(fid) not in review_contract.OPEN_SEVERITIES
            )
            if resolved:
                activity.emit("findings_resolved", run_dir, findings=resolved)
            state = _update_state(
                run_dir,
                reviewed_round=rounds,
                resolved_by_review=resolved,
                review={
                    "status": review_status,
                    **{k: counts[k] for k in ("must_fix", "should_fix")},
                },
                security={
                    "status": security_status,
                    "high": counts["high"],
                    "medium": counts["medium"],
                },
            )
        decision = _gate_decision(run_dir, "review", state)
        if decision is None:
            _open_gate(
                run_dir,
                change_id,
                "review",
                "clasifique cada finding (ACCEPTED/REJECTED/MODIFIED/DEFERRED/RESOLVED)",
                state,
            )
        blocking = (
            accepted_blocking(run_dir, state)
            if decision["decision"] in {"APPROVED", "MODIFIED"}
            else []
        )
        # motivos humanos por finding, leidos ANTES de cerrar el gate (despues ya no valen)
        notes = {
            d["finding_id"]: str(d.get("reason") or "").strip()
            for d in findings_decisions(run_dir, state).get("decisions", [])
        }
        _record_review_decisions(run_dir, rounds, decision, blocking, state)
        state = _apply_gate_decision(run_dir, change_id, "review", decision, state)
        if blocking:
            review_rounds = state.get("review_rounds", 0)
            reason = "findings bloqueantes aceptados: " + ", ".join(blocking)
            segments = report_segments(run_dir)
            details = "\n".join(
                segments.get(fid, fid).strip()
                + (f"\n  Nota del Human Reviewer: {notes[fid]}" if notes.get(fid) else "")
                for fid in blocking
            )
            # lo aceptado sigue valiendo aunque se agoten las rondas: reanudar lo retoma
            pending_fix = {"round": rounds, "blocking": blocking, "reason": reason,
                           "details": details[:8000],
                           # archivos que cita cada finding: su fix debe tocar alguno
                           "cited": {fid: finish_contract.cited_paths(segments.get(fid, ""))
                                     for fid in blocking}}
            if review_rounds >= limits.review_rounds:
                _escalate(
                    run_dir,
                    change_id,
                    f"findings bloqueantes aceptados tras {review_rounds} rondas de fix "
                    f"(tope {limits.review_rounds}): " + ", ".join(blocking),
                    pending_fix=pending_fix,
                )
                raise Blocked(f"{change_id}: findings bloqueantes persistentes -> ESCALATED")
            _start_review_fix(run_dir, state, pending_fix, review_rounds, limits.review_rounds)
            return _advance(change_id, executor)
        _update_state(run_dir, status="EVIDENCE_PENDING")
        return _advance(change_id, executor)

    # ---- 6 EVIDENCIA + gate release
    if status == "EVIDENCE_PENDING":
        state = _load_state(run_dir)
        first = not state.get("evidence")
        if first:
            import time

            activity.emit("phase_start", run_dir, phase="evidence", role="evidence")
            t0 = time.monotonic()
        _write_consolidated_evidence(change_id, state, run_dir)
        if first:
            activity.emit("phase_end", run_dir, phase="evidence", role="evidence",
                          duration_ms=int((time.monotonic() - t0) * 1000))
        decision = _gate_decision(run_dir, "release", state)
        if decision is None:
            _open_gate(
                run_dir,
                change_id,
                "release",
                "Release Manager decide con evidencia consolidada",
                state,
                **({} if state.get("evidence") == "CONSOLIDATED" else {"evidence": "CONSOLIDATED"}),
            )
        verdict = decision["decision"]
        activity.emit(
            "gate_decision", run_dir, gate="release", decision=verdict,
            by=decision.get("recorded_by"),
        )
        final = {"APPROVED": "READY FOR HUMAN MERGE", "REJECTED": "NOT READY"}.get(
            verdict, "ESCALATED"
        )
        state = _update_state(
            run_dir,
            status=final,
            evidence="CONSOLIDATED",
            awaiting_gate="",
            human_gates={**state["human_gates"], "release": verdict},
            gate_signers={**state.get("gate_signers", {}), "release": _signer(decision)},
            release_decision=decision,
            **({"stop_reason": f"gate release: {verdict}"} if final == "ESCALATED" else {}),
        )
        if final == "ESCALATED":
            activity.emit("escalated", run_dir, reason=f"gate release: {verdict}")
        (run_dir / "15-release-decision.json").write_text(
            json.dumps({**decision, "final_status": final}, indent=2), encoding="utf-8"
        )
        # resumen y trazabilidad tambien: no deben quedarse en "AWAITING RELEASE DECISION"
        _write_consolidated_evidence(change_id, state, run_dir)
        return state

    raise Blocked(f"{change_id}: estado {status} requiere accion humana explicita")


# ================================================================= parsing/consolidacion
_SKIP_RE = re.compile(
    r"pytest\.mark\.(?:skip|skipif|xfail)\b|pytest\.(?:skip|xfail|importorskip)\(|unittest\.skip"
)
_TEST_DEF_RE = re.compile(r"^\s*(?:async\s+)?def (test_\w+)", re.M)


def check_test_integrity(state: dict) -> dict | None:
    """Compara los tests del proyecto (worktree del run) contra la base del run: un
    `test_*` desaparecido o una marca skip/xfail NUEVA => FAIL con el motivo (AGENTS.md: no
    debilitar tests). Quitar un xfail esta permitido (p.ej. CR-003 arregla el defecto).
    Solo Python; en otros lenguajes se registra "no disponible". Sin git/base: None."""
    p = project()
    tests_rel = p.config.code.tests
    if not p.is_python():
        return {
            "command": f"test-integrity ({tests_rel})",
            "kind": "integrity",
            "returncode": 0,
            "stdout": f"test-integrity: no disponible para {p.config.code.language}",
            "stderr": "",
        }
    base = state.get("base_commit")
    if not base or not _has_git():
        return None
    cid = state.get("change_id")
    root = p.work_root(cid) if cid else p.root
    listed = _git(["ls-tree", "-r", "--name-only", base, "--", tests_rel])
    base_files = set(listed.stdout.split()) if listed.returncode == 0 else set()
    tests_dir = root / tests_rel
    current = (
        {f.relative_to(root).as_posix() for f in tests_dir.rglob("*.py")}
        if tests_dir.is_dir()
        else set()
    )
    problems = []
    for path in sorted(f for f in base_files | current if f.endswith(".py")):
        old = _git(["show", f"{base}:{path}"]).stdout if path in base_files else ""
        cur_path = root / path
        new = cur_path.read_text(encoding="utf-8", errors="replace") if cur_path.is_file() else ""
        removed = set(_TEST_DEF_RE.findall(old)) - set(_TEST_DEF_RE.findall(new))
        if removed:
            problems.append(f"{path}: tests eliminados o renombrados {sorted(removed)}")
        added = len(_SKIP_RE.findall(new)) - len(_SKIP_RE.findall(old))
        if added > 0:
            problems.append(f"{path}: {added} marca(s) skip/xfail nuevas")
    return {
        "command": f"test-integrity ({tests_rel} vs base del run)",
        "kind": "integrity",
        "returncode": 1 if problems else 0,
        "stdout": "" if problems else "test-integrity: OK",
        "stderr": "\n".join(problems),
    }


def _kind(result: dict) -> str:
    """Tipo de comando; resultados antiguos sin `kind` se infieren del comando."""
    if result.get("kind"):
        return str(result["kind"])
    command = str(result.get("command", ""))
    for kind in ("pytest", "ruff", "jest", "integrity"):
        if kind in command:
            return kind
    return "exit_code"


# Resumen final de `node --test`: "ℹ tests 21" (reporter spec) o "# tests 21" (TAP).
_NODE_TEST_RE = re.compile(r"^[ \t]*(?:ℹ|#)[ \t]+(tests|fail)[ \t]+(\d+)[ \t]*$", re.M)
# Secuencias de color/estilo ANSI (CSI): node colorea el resumen si detecta TTY/FORCE_COLOR.
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def node_test_counts(stdout: str) -> tuple[int, int] | None:
    """(tests, fallidos) del resumen de `node --test`; None si la salida no lo trae."""
    found = {k: int(n) for k, n in _NODE_TEST_RE.findall(_ANSI_RE.sub("", stdout))}
    if "tests" not in found:
        return None
    return found["tests"], found.get("fail", 0)


def parse_verification(v: dict) -> tuple[int, int, str]:
    """(tests, failed, lint) desde los resultados, segun el parser de cada tipo:
    pytest ("N passed, M failed, K errors"), jest ("Tests: M failed, N passed"),
    ruff/lint (exit code); exit_code solo cuenta en ok/FAIL, salvo que su salida sea el
    resumen de `node --test` ("ℹ tests N" / "ℹ fail N"). Sin linter: NOT_RUN."""
    tests = failed = 0
    lint_results = []
    for r in v.get("results", []):
        kind, out = _kind(r), f"{r.get('stdout', '')} {r.get('stderr', '')}"
        if kind == "pytest":
            passed = int(m.group(1)) if (m := re.search(r"(\d+) passed", out)) else 0
            fail = int(m.group(1)) if (m := re.search(r"(\d+) failed", out)) else 0
            # errores de coleccion/fixture tambien fallan (solo pytest: ruff dice "1 error")
            m = re.search(r"(\d+) errors?\b", r.get("stdout", ""))
            errs = int(m.group(1)) if m else 0
            tests += passed + fail + errs
            failed += fail + errs
        elif kind == "jest":
            line = m.group(0) if (m := re.search(r"Tests:[^\n]*", out)) else ""
            fail = int(m.group(1)) if (m := re.search(r"(\d+) failed", line)) else 0
            total = int(m.group(1)) if (m := re.search(r"(\d+) total", line)) else 0
            tests += total
            failed += fail
        elif kind == "exit_code" and (node := node_test_counts(r.get("stdout", ""))):
            tests += node[0]
            failed += node[1]
        elif kind in {"ruff", "lint"}:
            lint_results.append(r.get("returncode") == 0 or "All checks passed" in out)
    lint = "NOT_RUN" if not lint_results else ("PASS" if all(lint_results) else "FAIL")
    return tests, failed, lint


def count_findings(text: str) -> dict:
    def num(pattern: str) -> int:
        m = re.search(pattern, text, re.I)
        return int(m.group(1)) if m else 0

    return {
        "must_fix": num(r"MUST FIX:?\s*(\d+)"),
        "should_fix": num(r"SHOULD FIX:?\s*(\d+)"),
        "high": num(r"HIGH:?\s*(\d+)"),
        # la linea resumen manda ("MEDIUM: 0" ya no cuenta como 1); sin resumen, filas SEC
        "medium": num(r"MEDIUM:\s*(\d+)")
        if re.search(r"MEDIUM:\s*\d+", text, re.I)
        else len(re.findall(r"\|\s*MEDIUM\s*\|", text, re.I)),
    }


FINDING_ID_RE = re.compile(r"\b(?:RF|HR|SEC(?:-SCAN)?)-\d{2,}\b")
SEVERITY_RE = re.compile(r"\b(?:MUST FIX|SHOULD FIX|OPTIONAL|CRITICAL|HIGH|MEDIUM|LOW)\b", re.I)
BLOCKING_SEVERITIES = {"MUST FIX", "CRITICAL", "HIGH"}
# Reportes con findings clasificables, en orden: Reviewer IA, Human Reviewer, Security.
FINDING_REPORTS = ("08-review-report.md", "08b-human-review-findings.md", "09-security-report.md")
HUMAN_FINDINGS = "08b-human-review-findings.md"
# Una fila de finding empieza por su id: "RF-01 | ...", "| RF-01 | ...", "### SEC-01",
# "- **HR-01**".
_ROW_RE = re.compile(r"^\s*(?:[|>*-]|#+)?\s*\**\s*((?:RF|HR|SEC(?:-SCAN)?)-\d{2,})\b")
# Fila de tabla: el id seguido de "|" ("RF-01 | MUST FIX | ..." o "| RF-01 | ...").
_PIPE_ROW_RE = re.compile(r"^\s*\|?\s*\**\s*(?:RF|HR|SEC(?:-SCAN)?)-\d{2,}\b\**\s*\|")
# Fin de segmento: encabezado, linea resumen ("MUST FIX: 1", "HIGH: 0") o bloque de codigo.
_SEGMENT_END_RE = re.compile(
    r"^\s*(?:#|```|(?:MUST FIX|SHOULD FIX|OPTIONAL|CRITICAL|HIGH|MEDIUM|LOW)\s*:\s*\d)", re.I
)


def finding_segments(text: str) -> dict[str, str]:
    """finding id -> su extracto dentro de UN reporte: desde su fila (la linea que empieza por
    el id; si no hay, la primera linea que lo menciona) hasta la siguiente fila de otro
    finding, encabezado, linea resumen o bloque de codigo. Nunca cruza a otro reporte."""
    lines = text.splitlines()
    rows: dict[str, int] = {}
    rank: dict[str, int] = {}
    mentions: dict[str, int] = {}
    for n, line in enumerate(lines):
        if m := _ROW_RE.match(line):
            fid = m.group(1)
            # Varias lineas pueden empezar por el id (p.ej. "- RF-02 NO RESUELTO." en prosa y
            # despues "RF-02 | SHOULD FIX | ..."): gana la fila de tabla, luego la que nombra
            # una severidad; a igualdad, la primera.
            score = 2 if _PIPE_ROW_RE.match(line) else 1 if SEVERITY_RE.search(line) else 0
            if fid not in rows or score > rank[fid]:
                rows[fid], rank[fid] = n, score
        for fid in FINDING_ID_RE.findall(line):
            mentions.setdefault(fid, n)
    out: dict[str, str] = {}
    for fid in sorted(mentions, key=lambda f: rows.get(f, mentions[f])):
        start = rows.get(fid, mentions[fid])
        end = start + 1
        while end < len(lines):
            row = _ROW_RE.match(lines[end])
            if (row and row.group(1) != fid) or _SEGMENT_END_RE.match(lines[end]):
                break
            end += 1
        out[fid] = "\n".join(lines[start:end]).rstrip() + "\n"
    return out


def finding_reports(run_dir: Path) -> list[str]:
    """Texto de cada reporte con findings de la ronda actual (los que no existen, vacios)."""
    return [_read(run_dir / name) for name in FINDING_REPORTS]


def report_segments(run_dir: Path) -> dict[str, str]:
    """Extractos de todos los findings de la ronda, segmentando cada reporte por separado."""
    out: dict[str, str] = {}
    for text in finding_reports(run_dir):
        for fid, segment in finding_segments(text).items():
            out.setdefault(fid, segment)
    return out


def _row_severities(text: str) -> dict[str, str]:
    """Severidad de los findings que tienen fila PROPIA en el reporte (la linea que empieza
    por su id y nombra una severidad). Las meras menciones en prosa no cuentan."""
    out: dict[str, str] = {}
    for fid, segment in finding_segments(text).items():
        first = segment.split("\n", 1)[0]
        row = _ROW_RE.match(first)
        if row and row.group(1) == fid and (m := SEVERITY_RE.search(first)):
            out[fid] = m.group(0).upper()
    return out


def _archived_reports(run_dir: Path) -> list[str]:
    """Reportes con findings de rondas anteriores (`<reporte>-roundN.md`), la mas reciente
    primero."""
    def round_of(path: Path) -> int:
        m = re.search(r"-round(\d+)\.md$", path.name)
        return int(m.group(1)) if m else -1

    paths = [
        p for name in FINDING_REPORTS
        for p in run_dir.glob(f"{name.rpartition('.')[0]}-round*.md")
    ]
    return [_read(p) for p in sorted(paths, key=round_of, reverse=True)]


def finding_severities(run_dir: Path) -> dict[str, str]:
    """Severidad de cada finding: su fila en los reportes de la ronda actual; si en esta
    ronda solo se lo menciona en prosa (p.ej. el re-review comenta un finding de la ronda
    anterior), su fila en la ronda archivada mas reciente; si no, la primera severidad de su
    extracto actual. Sin severidad detectable => no se incluye."""
    out: dict[str, str] = {}
    for text in finding_reports(run_dir) + _archived_reports(run_dir):
        for fid, severity in _row_severities(text).items():
            out.setdefault(fid, severity)
    for fid, segment in report_segments(run_dir).items():
        first = segment.split("\n", 1)[0]
        m = SEVERITY_RE.search(first) or SEVERITY_RE.search(segment)
        if m:
            out.setdefault(fid, m.group(0).upper())
    return out


def findings_decisions(run_dir: Path, state: dict) -> dict:
    """Decisiones por finding VALIDAS: registradas con el gate review abierto (no antes)."""
    path = run_dir / "human-findings-decisions.json"
    if not path.is_file() or state.get("awaiting_gate") != "review":
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    opened, recorded = _parse_ts(state.get("gate_opened_at")), _parse_ts(data.get("recorded_at"))
    if opened is None or recorded is None or recorded < opened:
        return {}
    return data


def accepted_blocking(run_dir: Path, state: dict) -> list[str]:
    """Findings que el humano ACEPTO/MODIFICO Y que son bloqueantes: MUST FIX / HIGH, o los
    que el Human Reviewer marco "corregir en este ciclo" (`blocking`). Un SHOULD FIX aceptado
    sin esa marca NO dispara un ciclo de fix; sin severidad parseable se trata como
    bloqueante (conservador)."""
    data = findings_decisions(run_dir, state)
    if not data:
        return []  # sin decision explicita, ningun finding se auto-aplica (Gate 2 real)
    severities = finding_severities(run_dir)
    closed = set(state.get("resolved_by_review") or [])
    return [
        d["finding_id"]
        for d in data.get("decisions", [])
        if d["finding_id"] not in closed  # resuelto y verificado: nunca vuelve al Coder
        and d.get("decision") in {"ACCEPTED", "MODIFIED"}
        and (
            d.get("blocking") is True
            or severities.get(d["finding_id"], "MUST FIX") in BLOCKING_SEVERITIES
        )
    ]


def _record_review_decisions(
    run_dir: Path, round_no: int, decision: dict, blocking: list[str], state: dict
) -> None:
    """10-human-review-decisions.md (§17): decisiones por finding de cada ronda, append-only."""
    path = run_dir / "10-human-review-decisions.md"
    data = findings_decisions(run_dir, state)
    severities = finding_severities(run_dir)
    lines = [
        f"## Round {round_no} — gate review: {decision.get('decision')}",
        "",
        f"- Recorded by: {decision.get('recorded_by', 'unknown')} "
        f"at {decision.get('recorded_at', 'unknown')}",
        f"- Reason: {decision.get('reason', '')}",
        f"- Blocking accepted (authorize Coder Fix): {', '.join(blocking) or 'none'}",
        "- Resolved by the re-review (verdict checked against the diff, closed): "
        + (", ".join(state.get("resolved_by_review") or []) or "none"),
        "",
        "| Finding | Severity | Human decision | Blocking (fix) | Reason | Recorded by |",
        "|---|---|---|---|---|---|",
        *[
            f"| {d['finding_id']} | {severities.get(d['finding_id'], 'unknown')} "
            f"| {d['decision']} | {'yes' if d['finding_id'] in blocking else 'no'}"
            f"{' (human)' if d.get('blocking') is True else ''} "
            f"| {_cell(d.get('reason'))} | {_cell(d.get('recorded_by'))} |"
            for d in data.get("decisions", [])
        ],
        "",
    ]
    header = "" if path.is_file() else f"# Human review decisions — {run_dir.name}\n\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(header + "\n".join(lines) + "\n")


def _cell(value: object) -> str:
    """Texto seguro para una celda de tabla Markdown (una linea, sin barras)."""
    text = " ".join(str(value or "").split()).replace("|", "/")
    return text or "-"


def _as_dict(value: object, default: dict) -> dict:
    """Estados antiguos guardaban "NOT_RUN" como str: el shape de salida es siempre dict."""
    if isinstance(value, dict):
        return {**default, **value}
    return {**default, "status": value} if isinstance(value, str) else dict(default)


def build_factory_run(change_id: str, state: dict, run_dir: Path) -> dict:
    """Shape del curso: contadores de evidencia real, nunca opinion del LLM."""
    ver = state.get("verification", {})
    if isinstance(ver, str):
        ver = {"status": ver, "tests": 0, "failed": 0, "lint": "NOT_RUN"}
    return {
        "change_id": change_id,
        "status": "AWAITING RELEASE DECISION"
        if state["status"] == "EVIDENCE_PENDING"
        else state["status"],
        "requirements": state["human_gates"].get("requirements", "PENDING"),
        "plan": state["human_gates"].get("plan", "PENDING"),
        "implementation": "COMPLETE"
        if (run_dir / "05-coder-report.md").exists()
        else "NOT_STARTED",
        "test_analysis": "COMPLETE"
        if (run_dir / "06-test-analysis.md").exists()
        else "NOT_STARTED",
        "verification": {
            "status": ver.get("status", "NOT_RUN"),
            "tests": ver.get("tests", 0),
            "failed": ver.get("failed", 0),
            "lint": ver.get("lint", "NOT_RUN"),
        },
        "review": _as_dict(
            state.get("review"), {"status": "NOT_RUN", "must_fix": 0, "should_fix": 0}
        ),
        "security": _as_dict(state.get("security"), {"status": "NOT_RUN", "high": 0, "medium": 0}),
        "evidence": {
            "status": state.get("evidence", "PENDING"),
            "summary": "14-evidence-summary.md",
            "traceability": "traceability.md",
            "run_summary": "factory-run.json",
        },
        "human_gates": {
            "product_owner": state["human_gates"].get("requirements", "PENDING"),
            "tech_lead": state["human_gates"].get("plan", "PENDING"),
            "reviewer": state["human_gates"].get("review", "PENDING"),
            "release_manager": state["human_gates"].get("release", "PENDING"),
        },
        # quien firmo cada gate y con que rol (las claves de human_gates son el rol esperado)
        "gate_signers": state.get("gate_signers", {}),
        "iterations": state.get("iterations", 0),
        "traceability_gaps": traceability_gaps(compute_traceability(run_dir)),
        "history": state.get("transitions", []),
        # solo runs --adk: proveedor/modelo/temperatura pedida y efectiva por rol
        **({"models": state["models"]} if state.get("models") else {}),
        # solo a partir del 2o intento (Reintentar): el run 1 conserva el shape del curso
        **(
            {"attempt": state.get("attempt", 1), "previous_attempts": state["previous_attempts"]}
            if state.get("previous_attempts")
            else {}
        ),
    }


def build_evidence_summary(run: dict, run_dir: Path) -> str:
    present = sorted(p.name for p in run_dir.iterdir() if p.is_file())
    return (
        "\n".join(
            [
                f"# Evidence summary — {run['change_id']}",
                "",
                f"- Estado: **{run['status']}**",
                f"- Verification: {run['verification']}",
                f"- Review: {run['review']}",
                f"- Security: {run['security']}",
                f"- Gates humanos: {run['human_gates']}",
                f"- Firmas: {'; '.join(signed_gates(run))}",
                f"- Iteraciones fix: {run['iterations']}",
                *(
                    [
                        f"- Intento {run.get('attempt', 1)}; anteriores: "
                        + "; ".join(
                            f"#{a['n']} {a['status']} ({a.get('stop_reason') or '-'})"
                            for a in run["previous_attempts"]
                        )
                    ]
                    if run.get("previous_attempts")
                    else []
                ),
                f"- Traceability gaps ({UNMAPPED}): {run.get('traceability_gaps', 0)}",
                f"- Artefactos ({len(present)}): {', '.join(present)}",
                "",
                "> Generado por factory_app/orchestrator desde evidencia real del run.",
                "",
            ]
        )
        + "\n"
    )


AC_RE = re.compile(r"AC-[A-Za-z0-9]+\.\d+")  # default; cada proyecto define [ids]
UNMAPPED = "UNMAPPED"


def _diff_files(run_dir: Path) -> list[str]:
    # una entrada de codigo puede ser carpeta ("js") o archivo ("index.html")
    areas = [c.strip("/") for c in _code_paths()]
    return [
        f
        for f in _git(["diff", "--name-only", _run_diff_range(run_dir)]).stdout.splitlines()
        if any(f == a or f.startswith(a + "/") for a in areas)
    ]


_AC_BOUNDARY = r"(?![\w.])"  # "AC-01" no cita "AC-010" ni "AC-01.2"
_TASK_WORD_RE = re.compile(r"\b(?:Task|Tarea|Paso|Step)\s*#?\s*(\d+)\b", re.I)
_TASK_NUM_RE = re.compile(r"^\s*(?:[-*]\s+)?\**\s*(\d+)[.)]\s")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _plan_cites(lines: list[str], ac: str) -> list[str]:
    """Lineas del plan que vinculan un AC: la linea que lo cita, el encabezado de su seccion
    (p. ej. "### B. Relay Server (`server/relay.mjs`)") y su bloque (las sub-vinetas mas
    indentadas debajo; si es un encabezado, hasta el siguiente encabezado de igual o mayor
    nivel). Asi un plan en prosa tambien enlaza tareas y archivos."""
    cite = re.compile(re.escape(ac) + _AC_BOUNDARY)
    out: list[str] = []
    for n, line in enumerate(lines):
        if not cite.search(line):
            continue
        out.append(line)
        heading = re.match(r"^(#+)\s", line)
        if not heading:
            section = next((h for h in reversed(lines[:n]) if re.match(r"^#+\s", h)), None)
            if section:
                out.append(section)
        for nxt in lines[n + 1 :]:
            if heading:
                other = re.match(r"^(#+)\s", nxt)
                if other and len(other.group(1)) <= len(heading.group(1)):
                    break
            elif nxt.strip() and _indent(nxt) <= _indent(line):
                break
            out.append(nxt)
    return out


def _task_ids(line: str) -> set[str]:
    """TASK-1 / T1, y tambien "Task 1", "Tarea 1", "Paso 1" o "1." al inicio -> T1."""
    ids = set(re.findall(r"\b(?:TASK-\d+|T\d+)\b", line))
    ids |= {f"T{n}" for n in _TASK_WORD_RE.findall(line)}
    if m := _TASK_NUM_RE.match(line):
        ids.add(f"T{m.group(1)}")
    return ids


def _match_diff(planned: set[str], diff_files: set[str]) -> set[str]:
    """Archivos planeados que el diff cambio. Una ruta parcial ("sync.js", "js/app.js" desde
    otra raiz) vale si coincide con el final de UNA sola ruta del diff."""
    out = set(planned & diff_files)
    for item in planned - diff_files:
        tail = item.lstrip("./")
        hits = [f for f in diff_files if f == tail or f.endswith("/" + tail)]
        if len(hits) == 1:
            out.add(hits[0])
    return out


def compute_traceability(run_dir: Path) -> list[dict]:
    """Req/AC -> Task -> Code -> Test -> Finding -> Human decision, solo con vinculos
    EVIDENCIABLES (el plan cita el AC; el diff contiene el archivo; un test cita el AC;
    un finding cita el AC). Si no hay vinculo => UNMAPPED, nunca relleno."""
    p = project()
    ac_re = re.compile(p.config.ids.acceptance)
    acs = sorted(set(ac_re.findall(_read(run_dir / "00-change-request.md"))))
    plan_lines = _read(run_dir / "03-implementation-plan.md").splitlines()
    diff_files = set(_diff_files(run_dir))
    tests_by_ac: dict[str, list[str]] = {}
    tests_dir = p.work_root(run_dir.name) / p.config.code.tests
    from .tools import is_test_file_name

    test_files = (
        sorted(f for f in tests_dir.rglob("*") if f.is_file() and is_test_file_name(f.name))
        if tests_dir.is_dir()
        else []
    )
    for tf in test_files:
        text = tf.read_text(encoding="utf-8", errors="replace")
        # python: `def test_x`; js/ts: `test("...")` / `it("...")` / `describe("...")`
        pattern = r"(?m)^(?=\s*(?:async\s+)?def test_|\s*(?:test|it|describe)\()"
        for chunk in re.split(pattern, text):
            name = re.match(
                r"\s*(?:async\s+)?def (test_\w+)|\s*(?:test|it|describe)\(\s*['\"`]([^'\"`]+)",
                chunk,
            )
            if not name:
                continue
            label = name.group(1) or name.group(2)
            for ac in set(ac_re.findall(chunk)):
                tests_by_ac.setdefault(ac, []).append(f"{tf.name}::{label}")
    segments = report_segments(run_dir)
    dec_path = run_dir / "human-findings-decisions.json"
    decisions = (
        {
            d["finding_id"]: d["decision"]
            for d in json.loads(dec_path.read_text(encoding="utf-8")).get("decisions", [])
        }
        if dec_path.is_file()
        else {}
    )
    rows = []
    for ac in acs:
        cited = _plan_cites(plan_lines, ac)
        tasks = sorted({t for line in cited for t in _task_ids(line)})
        planned_files = {
            f for line in cited for f in re.findall(r"[\w./-]+\.[A-Za-z0-9]+", line)
        }
        code = sorted(_match_diff(planned_files, diff_files))  # planeado Y realmente cambiado
        cites = re.compile(re.escape(ac) + _AC_BOUNDARY)
        findings = sorted(fid for fid, seg in segments.items() if cites.search(seg))
        rows.append(
            {
                "ac": ac,
                "tasks": tasks or [UNMAPPED],
                "code": code or [UNMAPPED],
                "tests": tests_by_ac.get(ac) or [UNMAPPED],
                "findings": findings or ["-"],
                "decisions": [decisions.get(f, "-") for f in findings] or ["-"],
            }
        )
    return rows


def traceability_gaps(rows: list[dict]) -> int:
    return sum(
        1 for r in rows for col in ("tasks", "code", "tests") if r[col] == [UNMAPPED]
    )


def build_traceability(run: dict, run_dir: Path) -> str:
    rows = compute_traceability(run_dir)
    diff_files = _diff_files(run_dir)
    table = [
        f"| {r['ac']} | {', '.join(r['tasks'])} | {', '.join(r['code'])} | "
        f"{', '.join(r['tests'])} | {', '.join(r['findings'])} | {', '.join(r['decisions'])} |"
        for r in rows
    ]
    gaps = traceability_gaps(rows)
    return (
        "\n".join(
            [
                f"# Traceability — {run['change_id']}",
                "",
                "| Req / AC | Task | Code | Test | Finding | Human decision |",
                "|---|---|---|---|---|---|",
                *(table or ["| (no AC-* in the Change Request) | - | - | - | - | - |"]),
                "",
                f"**Traceability gaps ({UNMAPPED}): {gaps}** — vinculos que la evidencia del "
                "run no sustenta; el Release Manager debe considerarlos antes de decidir."
                if gaps
                else "Traceability gaps: 0",
                "",
                f"Files changed in the run (git diff {_run_diff_range(run_dir)}): "
                + (", ".join(diff_files) or "none recorded"),
                f"Gates: {json.dumps(run['human_gates'])}",
                f"Firmas: {'; '.join(signed_gates(run))}",
                f"Estado final: {run['status']} — el merge final es exclusivamente humano.",
                "",
            ]
        )
        + "\n"
    )


if __name__ == "__main__":
    import sys

    from .context import set_project
    from .project import load_project

    args = sys.argv[1:]
    if "--project" in args:  # otro proyecto: python -m factory_app.orchestrator CR-1 --project P
        i = args.index("--project")
        set_project(load_project(args[i + 1]))
        args = args[:i] + args[i + 2 :]
    mode = "adk" if "--adk" in args else "fake"
    args = [a for a in args if a != "--adk"]
    if mode == "adk":  # credenciales: ~/.agentic-factory/credentials.json (Ajustes de Studio)
        from . import credentials

        credentials.apply_to_env()
    ex: AgentExecutor = ADKExecutor() if mode == "adk" else FakeExecutor()
    try:
        st = advance(args[0], ex)
        print(f"status: {st['status']}")
    except (AwaitingHuman, Blocked) as exc:
        print(f"\nSTOP: {exc}")
        sys.exit(3)
    except TransientModelError as exc:
        print(f"\nREASUMIBLE: {exc}")
        sys.exit(4)
