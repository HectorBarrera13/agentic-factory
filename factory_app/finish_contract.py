"""Cierre explicito y verificable de una ronda del Coder (implement / fix).

Antes, la ronda terminaba cuando el modelo respondia texto en lugar de llamar a una
herramienta: "sustituire las pruebas..." contaba como fin de la ronda (CR-10) y el run
gastaba verificacion, review y rondas de fix en repetir el mismo resultado.

Ahora la ronda solo cierra con `finish_fix`, y el MOTOR (sin modelo) comprueba:
- cada id que la ronda debe atender (findings aceptados, `VERIFY` o `PLAN`) esta declarado
  como resuelto o como no resuelto (con motivo); ninguno se pierde;
- cada resuelto nombra archivos que de verdad cambiaron en la ronda (diff desde su commit
  de inicio); si el finding cita archivos del proyecto, al menos uno de ellos cambio.

El resultado es siempre uno de tres: completa, no pudo (con motivo) o no cerro. El
orquestador le da a cada uno una transicion fija (ver IMPLEMENT_PENDING).
"""

from __future__ import annotations

import contextlib
import re
import subprocess
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from .context import work_root

VERIFY_ID = "VERIFY"  # ronda por verificacion fallida
PLAN_ID = "PLAN"  # implementacion del plan aprobado
REVIEW_FIX_PREFIX = "findings bloqueantes aceptados:"

# Solo el plan puede cerrar sin cambios, declarandolo con motivo (el CR ya estaba cubierto);
# un finding o una verificacion fallida nunca se resuelven sin tocar codigo.
NO_CHANGES = re.compile(r"^\s*(?:no changes|sin cambios)\s*[:\-—]\s*(.{10,})$", re.I | re.S)
_ENTRY = re.compile(r"^\s*([A-Za-z][\w-]*)\s*:\s*(.*)$", re.S)
_PATH = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.[A-Za-z0-9]{1,6})(?::\d+)?")


@dataclass
class Round:
    base: str  # commit de inicio de la ronda
    required: list[str]  # ids que la ronda debe declarar
    cited: dict[str, list[str]] = field(default_factory=dict)  # id -> rutas citadas
    root: Path | None = None
    declared: dict | None = None  # ultima declaracion ACEPTADA por la herramienta
    rejected: list[str] = field(default_factory=list)  # por que se rechazo el ultimo intento


_round: ContextVar[Round | None] = ContextVar("coder_round", default=None)


@contextlib.contextmanager
def expecting(rnd: Round):
    """Durante la fase, `finish_fix` valida y registra contra esta ronda."""
    token = _round.set(rnd)
    try:
        yield rnd
    finally:
        _round.reset(token)


def active_round() -> Round | None:
    return _round.get()


def required_ids(fix_reason: str) -> list[str]:
    """Que ids debe cerrar la ronda, segun por que se abrio."""
    if not fix_reason:
        return [PLAN_ID]
    if fix_reason == "verification FAIL":
        return [VERIFY_ID]
    if fix_reason.startswith(REVIEW_FIX_PREFIX):
        ids = [i.strip().upper() for i in fix_reason[len(REVIEW_FIX_PREFIX):].split(",")]
        return [i for i in ids if i] or [VERIFY_ID]
    return [VERIFY_ID]


def cited_paths(text: str) -> list[str]:
    """Rutas de archivo que cita el texto de un finding (`js/app.js:120` -> js/app.js)."""
    seen: list[str] = []
    for m in _PATH.finditer(text or ""):
        path = m.group(1).removeprefix("./")
        if "/" in path and path not in seen:
            seen.append(path)
    return seen


def changed_files(root: Path, base: str) -> set[str]:
    """Archivos que cambiaron desde `base`: commiteados en la rama y aun sin commitear."""

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=root, text=True, capture_output=True, encoding="utf-8",
            errors="replace", check=False,
        ).stdout

    out = set(filter(None, git("diff", "--name-only", "--no-renames", base).splitlines()))
    for line in git("status", "--porcelain", "-uall", "--no-renames").splitlines():
        if len(line) > 3:
            out.add(line[3:].strip().strip('"'))
    return {p.replace("\\", "/") for p in out}


def _split_files(text: str) -> list[str]:
    parts = re.split(r"[,;\s]+", text.strip())
    clean = (p.strip().strip("`'\"").removeprefix("./").replace("\\", "/") for p in parts)
    return [p for p in clean if p]


def parse(resolved: list[str], unresolved: list[str], summary: str) -> dict | str:
    """La declaracion como datos, o el error de formato (texto)."""
    decl: dict = {"resolved": {}, "unresolved": {}, "summary": str(summary or "").strip()}
    for kind, entries in (("resolved", resolved), ("unresolved", unresolved)):
        if isinstance(entries, str):
            entries = [entries]
        for entry in entries or []:
            m = _ENTRY.match(str(entry))
            if not m:
                return (f"{kind}: {str(entry)[:80]!r} no tiene el formato 'ID: ...' "
                        "(p.ej. 'RF-01: js/app.js, tests/app.test.mjs')")
            fid, rest = m.group(1).upper(), m.group(2).strip()
            if fid in decl["resolved"] or fid in decl["unresolved"]:
                return f"{fid} aparece dos veces: cada id va una sola vez, en resolved O unresolved"
            if kind == "resolved" and (none := NO_CHANGES.match(rest)):
                decl.setdefault("no_changes", {})[fid] = none.group(1).strip()
                decl[kind][fid] = []
                continue
            decl[kind][fid] = _split_files(rest) if kind == "resolved" else rest
    return decl


def problems(decl: dict | None, rnd: Round, changed: set[str]) -> list[str]:
    """Por que la declaracion no cierra la ronda ([] = cierra). Determinista: solo mira la
    declaracion, los ids de la ronda y el diff."""
    if decl is None:
        if rnd.rejected:
            return ["tu ultimo finish_fix fue rechazado", *rnd.rejected]
        return ["la ronda no se cerro: llama finish_fix al terminar (responder texto no la "
                "cierra)"]
    out: list[str] = []
    required = set(rnd.required)
    declared = set(decl["resolved"]) | set(decl["unresolved"])
    if missing := [i for i in rnd.required if i not in declared]:
        out.append("falta declarar " + ", ".join(missing)
                   + " (cada uno en resolved o en unresolved)")
    if extra := sorted(declared - required):
        out.append(", ".join(extra) + " no es un id de esta ronda (son: "
                   + ", ".join(rnd.required) + ")")
    for fid, files in decl["resolved"].items():
        if fid not in required:
            continue
        if fid in decl.get("no_changes", {}):
            if fid != PLAN_ID:
                out.append(f"{fid}: un finding o una verificacion no se resuelven sin cambiar "
                           "codigo: aplica el cambio o declaralo en unresolved con el motivo")
            elif changed:
                out.append(f"{fid}: dices 'sin cambios' pero cambiaste "
                           + ", ".join(sorted(changed)[:5]) + ": lista esos archivos")
            continue
        if not files:
            out.append(f"{fid}: di que archivos cambiaste ('{fid}: ruta/a, ruta/b')")
            continue
        if untouched := [f for f in files if f not in changed]:
            out.append(f"{fid}: " + ", ".join(untouched) + " no cambio en esta ronda "
                       "(nada se escribio ahi): aplica el cambio o declara el finding "
                       "en unresolved con el motivo")
            continue
        cited = [c for c in rnd.cited.get(fid, []) if rnd.root and (rnd.root / c).is_file()]
        if cited and not set(cited) & set(files):
            out.append(f"{fid}: el finding trata de " + ", ".join(cited) + " y ninguno "
                       "cambio: corrige ahi o declara el finding en unresolved con el motivo")
    for fid, why in decl["unresolved"].items():
        if fid in required and len(why) < 10:
            out.append(f"{fid}: explica en unresolved por que no se pudo resolver")
    return out


def finish_fix(resolved: list[str], unresolved: list[str], summary: str) -> dict:
    """Close your Coder round. REQUIRED: the round only ends with this call; ending with
    text (a plan, "I will change X") leaves it open and the factory asks you again.

    Call it AFTER your edits are written. The factory checks it against the real diff of
    this round: a finding you call resolved must name files that changed in this round.

    Args:
        resolved: One entry per id you fixed, "ID: file1, file2" with the files you changed
            for it, e.g. ["RF-01: tests/app.test.mjs, js/app.js"]. Ids: the accepted findings
            of this round, or VERIFY (verification fix) / PLAN (initial implementation).
            Only PLAN may be "PLAN: no changes: <why the code already does it>".
        unresolved: One entry per id you could NOT fix, "ID: concrete reason" (a human
            decides). [] when everything was fixed.
        summary: One or two sentences on what changed.

    Returns:
        {"ok": True, ...} when the round is closed, or {"ok": False, "error": ...}:
        nothing was recorded; fix what it says (or the code) and call it again.
    """
    rnd = _round.get()
    decl = parse(resolved, unresolved, summary)
    if isinstance(decl, str):
        if rnd is not None:
            rnd.rejected = [decl]
        return {"ok": False, "error": f"cierre rechazado, nada se registro: {decl}"}
    if rnd is None:
        return {"ok": True, "note": "fuera de una ronda del Coder: no hay nada que cerrar"}
    root = rnd.root or work_root()
    found = problems(decl, rnd, changed_files(root, rnd.base))
    if found:
        rnd.rejected = found
        return {"ok": False, "error": "cierre rechazado, nada se registro: " + "; ".join(found)}
    rnd.declared, rnd.rejected = decl, []
    return {"ok": True, "closed": sorted(decl["resolved"]),
            "unresolved": sorted(decl["unresolved"]),
            "next": "ronda cerrada: termina tu turno con el reporte de archivos cambiados"}


def render(decl: dict | None) -> str:
    """La declaracion para el reporte de la ronda (evidencia legible)."""
    if not decl:
        return ""
    lines = ["", "## Cierre declarado (finish_fix, comprobado contra el diff)", ""]
    for fid, files in decl["resolved"].items():
        why = decl.get("no_changes", {}).get(fid)
        lines.append(f"- {fid}: resuelto sin cambios — {why}" if why is not None
                     else f"- {fid}: resuelto — {', '.join(files)}")
    for fid, why in decl["unresolved"].items():
        lines.append(f"- {fid}: NO resuelto — {why}")
    if decl.get("summary"):
        lines += ["", decl["summary"]]
    return "\n".join(lines) + "\n"
