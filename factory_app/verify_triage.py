"""Triage de una verificacion fallida: ¿fallo el CAMBIO o fallo lo que hay alrededor?

Antes todo FAIL de verificacion iba al Coder como ronda de fix y, agotadas las rondas, el
run quedaba ESCALATED como si el Change Request no saliera: un comando sin configurar, un
ejecutable que no existe en el equipo o tests que ya fallaban antes del cambio terminaban
obligando a Reintentar (todo el flujo desde intake) sin que el CR tuviera la culpa.

Cada comando fallido se clasifica en una de tres causas:

- ``environment``: el comando no pudo correr (ejecutable inexistente, sin comandos
  configurados, script de npm inexistente, modulo de la herramienta no instalado, error de
  uso de pytest/ruff). Ningun Coder lo arregla: el run se BLOQUEA (reanudable) sin gastar
  rondas de fix ni intentos.
- ``preexisting``: el mismo comando ya fallaba en la linea base (el worktree del run ANTES
  del Coder) y el cambio no agrego fallos. Tambien bloquea: lo decide un humano.
- ``change``: lo demas (incluida la guardia de integridad de tests). Va al Coder.

Una senal "suave" de entorno (p. ej. ``Missing script``) NO cuenta como entorno si ese
comando pasaba en la linea base: entonces el cambio lo rompio (p. ej. el Coder borro el
script del package.json). Solo el ejecutable inexistente y la falta de comandos son
entorno siempre.
"""

from __future__ import annotations

import re

ENVIRONMENT = "environment"
PREEXISTING = "preexisting"
CHANGE = "change"

NO_COMMANDS = "(sin comandos de verificacion)"

# El comando no pudo arrancar: nada en el codigo del run lo explica.
_HARD_ENV = (
    re.compile(r"comando no encontrado", re.I),
    re.compile(r"is not recognized as an internal or external command", re.I),
    re.compile(r"(?:^|\s)command not found", re.I),
)
# Senales de entorno/config que, en teoria, un cambio tambien podria provocar.
_SOFT_ENV = (
    re.compile(r"missing script", re.I),  # npm run <x> sin ese script
    re.compile(r"ERR_PNPM_NO_SCRIPT|Command \"[^\"]+\" not found", re.I),  # pnpm / yarn
    re.compile(r"Could not read package\.json|ENOENT[^\n]*package\.json", re.I),
)


def _module_of(command: str) -> str | None:
    """`python -m pytest -q` -> "pytest" (la herramienta que corre el comando)."""
    parts = command.split()
    if "-m" in parts and parts.index("-m") + 1 < len(parts):
        return parts[parts.index("-m") + 1]
    return None


def env_signal(result: dict) -> tuple[str, str] | None:
    """("hard"|"soft", motivo) si la salida de un comando fallido delata un problema de
    entorno o configuracion; None si parece un fallo real (tests/lint)."""
    if result.get("returncode") == 0:
        return None
    command = str(result.get("command", ""))
    out = f"{result.get('stdout', '')}\n{result.get('stderr', '')}"
    if command == NO_COMMANDS:
        return "hard", "no hay comandos de verificacion configurados"
    if result.get("returncode") is None and "timeout" not in str(result.get("stderr", "")):
        return "hard", f"el comando no pudo ejecutarse: {str(result.get('stderr', '')).strip()}"
    for pattern in _HARD_ENV:
        if m := pattern.search(out):
            return "hard", f"ejecutable no disponible ({m.group(0).strip()})"
    for pattern in _SOFT_ENV:
        if m := pattern.search(out):
            return "soft", f"configuracion del comando ({m.group(0).strip()})"
    module = _module_of(command)
    if module and re.search(rf"No module named '?{re.escape(module)}\b", out):
        return "soft", f"la herramienta '{module}' no esta instalada en el entorno"
    kind = str(result.get("kind", ""))
    rc = result.get("returncode")
    if kind == "pytest" and rc in (3, 4):  # error interno / error de uso de pytest
        return "soft", f"pytest no pudo correr (codigo {rc}: error interno o de uso)"
    if kind == "ruff" and rc == 2:  # configuracion invalida u opciones de CLI
        return "soft", "ruff no pudo correr (codigo 2: configuracion u opciones invalidas)"
    return None


def _counts(result: dict) -> tuple[int, int]:
    from .orchestrator import parse_verification

    tests, failed, _ = parse_verification({"results": [result]})
    return tests, failed


def _by_command(v: dict | None) -> dict[str, dict]:
    return {str(r.get("command")): r for r in (v or {}).get("results", [])}


def classify(result: dict, baseline: dict | None) -> tuple[str, str]:
    """(causa, motivo) de UN comando fallido frente a la linea base (si la hay)."""
    if result.get("kind") == "integrity":
        return CHANGE, "integridad de tests: el cambio debilito tests existentes"
    base = _by_command(baseline).get(str(result.get("command")))
    signal = env_signal(result)
    if signal and signal[0] == "hard":
        return ENVIRONMENT, signal[1]
    if base is not None and base.get("returncode") == 0:
        return CHANGE, "pasaba antes del cambio y ahora falla"
    if signal:
        return ENVIRONMENT, signal[1]
    if base is None:
        return CHANGE, "fallo de tests/lint (sin linea base para comparar)"
    now_tests, now_failed = _counts(result)
    base_tests, base_failed = _counts(base)
    if now_tests and base_tests and now_failed > base_failed:
        return CHANGE, f"fallos nuevos: {now_failed} ahora vs {base_failed} antes del cambio"
    return PREEXISTING, (
        f"ya fallaba antes del cambio ({base_failed} fallido(s) en la linea base)"
        if base_tests else "ya fallaba antes del cambio (mismo comando en la linea base)"
    )


def triage(v: dict, baseline: dict | None = None) -> dict:
    """Clasifica cada comando fallido. `cause` del conjunto:

    - "pass": nada fallo.
    - "environment": algun comando no pudo correr -> bloquear (aunque haya otros fallos:
      sin entorno sano la verificacion no dice nada del cambio).
    - "change": hay fallos atribuibles al cambio -> ronda de fix del Coder.
    - "preexisting": todo lo que falla ya fallaba antes -> bloquear para un humano.
    """
    failures = []
    for r in v.get("results", []):
        if r.get("returncode") == 0:
            continue
        cause, why = classify(r, baseline)
        failures.append({"command": r.get("command"), "cause": cause, "why": why})
    causes = {f["cause"] for f in failures}
    if not failures:
        overall = "pass"
    elif ENVIRONMENT in causes:
        overall = ENVIRONMENT
    elif CHANGE in causes:
        overall = CHANGE
    else:
        overall = PREEXISTING
    return {"cause": overall, "failures": failures, "baseline": baseline is not None}


def describe(t: dict, only: str | None = None) -> str:
    """Lineas legibles `- <comando>: <motivo>` (de una causa o de todas)."""
    return "\n".join(
        f"- {f['command']}: {f['why']}"
        for f in t.get("failures", [])
        if only is None or f["cause"] == only
    )
