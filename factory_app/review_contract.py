"""Cierre explicito y verificable de una re-review (Reviewer y Security).

CR-10: tras el fix de RF-01 el Reviewer respondio `MUST FIX: 0 / SHOULD FIX: 0` sin abrir un
archivo ni decir si RF-01 quedo resuelto, y el gate se aprobo sobre eso. Ahora, en una
re-review, cada finding que la ronda de fix mando corregir necesita un veredicto con
`finish_review`, y el MOTOR (sin modelo) comprueba:
- cada finding del fix que le toca a este agente (RF/HR al Reviewer, SEC al Security) tiene
  UN veredicto: RESOLVED o PERSISTS;
- un RESOLVED cita como evidencia un archivo que cambio en la rama del run;
- el reporte no se contradice: un PERSISTS tiene su fila con severidad y un RESOLVED no
  sigue como MUST FIX / SHOULD FIX.
Sin veredicto valido tras insistir, el run se bloquea (reviewer_incomplete) en vez de abrir el
gate con un reporte que no dice nada del fix.
"""

from __future__ import annotations

import contextlib
import re
from contextvars import ContextVar
from dataclasses import dataclass, field

from .finish_contract import REVIEW_FIX_PREFIX, cited_paths

RESOLVED, PERSISTS = "RESOLVED", "PERSISTS"
_ENTRY = re.compile(r"^\s*([A-Za-z][\w-]*)\s*:\s*([A-Za-z]+)\s*[:\-—]\s*(.*)$", re.S)
_STATUS = {"RESOLVED": RESOLVED, "RESUELTO": RESOLVED, "PERSISTS": PERSISTS,
           "PERSISTE": PERSISTS}
OPEN_SEVERITIES = {"MUST FIX", "SHOULD FIX", "CRITICAL", "HIGH", "MEDIUM"}
_OWNER = {"review": ("RF-", "HR-"), "security": ("SEC-",)}


@dataclass
class ReviewRound:
    required: list[str]  # findings del fix que este agente debe juzgar
    changed: set[str]  # archivos que cambio la rama del run
    declared: dict | None = None  # id -> (estado, evidencia), ultimo veredicto ACEPTADO
    rejected: list[str] = field(default_factory=list)


_round: ContextVar[ReviewRound | None] = ContextVar("review_round", default=None)


@contextlib.contextmanager
def expecting(rnd: ReviewRound):
    token = _round.set(rnd)
    try:
        yield rnd
    finally:
        _round.reset(token)


def active_round() -> ReviewRound | None:
    return _round.get()


def fixed_ids(last_fix_reason: str, phase: str) -> list[str]:
    """Findings que la ultima ronda de fix mando corregir y que juzga `phase`."""
    if not str(last_fix_reason).startswith(REVIEW_FIX_PREFIX):
        return []
    ids = [i.strip().upper() for i in last_fix_reason[len(REVIEW_FIX_PREFIX):].split(",")]
    owners = _OWNER.get(phase, ())
    return [i for i in ids if i.startswith(owners)]


def parse(verdicts: list[str]) -> dict | str:
    if isinstance(verdicts, str):
        verdicts = [verdicts]
    out: dict[str, tuple[str, str]] = {}
    for entry in verdicts or []:
        m = _ENTRY.match(str(entry))
        status = _STATUS.get(m.group(2).upper()) if m else None
        if not m or status is None:
            return (f"{str(entry)[:80]!r} no tiene el formato 'ID: RESOLVED: evidencia' o "
                    "'ID: PERSISTS: por que'")
        fid = m.group(1).upper()
        if fid in out:
            return f"{fid} aparece dos veces: un solo veredicto por finding"
        out[fid] = (status, m.group(3).strip())
    return out


def problems(decl: dict | None, rnd: ReviewRound, report: str | None = None) -> list[str]:
    """Por que el veredicto no cierra la re-review ([] = cierra). `report`: el reporte final
    del agente (None = aun no existe: la herramienta valida antes de que lo escriba)."""
    if decl is None:
        if rnd.rejected:
            return ["tu ultimo finish_review fue rechazado", *rnd.rejected]
        return ["falta el veredicto de los findings corregidos: llama finish_review con "
                + ", ".join(rnd.required)]
    out: list[str] = []
    if missing := [i for i in rnd.required if i not in decl]:
        out.append("falta el veredicto de " + ", ".join(missing))
    if extra := sorted(set(decl) - set(rnd.required)):
        out.append(", ".join(extra) + " no se mando corregir en esta ronda (son: "
                   + ", ".join(rnd.required) + "); los findings nuevos van en el reporte")
    for fid in rnd.required:
        if fid not in decl:
            continue
        status, why = decl[fid]
        if len(why) < 10:
            out.append(f"{fid}: da la evidencia concreta del veredicto")
        elif status == RESOLVED and not set(cited_paths(why)) & rnd.changed:
            out.append(f"{fid}: RESOLVED debe citar un archivo que cambio en el run "
                       f"(archivo:linea); cambiaron: {', '.join(sorted(rnd.changed)[:8])}")
    if report is not None:
        from .orchestrator import _row_severities

        rows = _row_severities(report)
        for fid in rnd.required:
            status = decl.get(fid, ("", ""))[0]
            if status == PERSISTS and fid not in rows:
                out.append(f"{fid}: dices que persiste pero tu reporte no lo lista: agrega "
                           f"su fila `{fid} | <severidad> | ...`")
            if status == RESOLVED and rows.get(fid) in OPEN_SEVERITIES:
                out.append(f"{fid}: dices RESOLVED pero tu reporte lo deja como {rows[fid]}")
    return out


def finish_review(verdicts: list[str], summary: str) -> dict:
    """Give your verdict on each finding the last fix round was sent to correct. REQUIRED on a
    re-review: without it the review does not close and the factory asks you again.

    Read the changed code first (inspect_git_diff / read tools). The factory checks the
    verdicts against the run diff and against your final report.

    Args:
        verdicts: One entry per finding of REVIEW_CONTRACT:
            "ID: RESOLVED: file:line evidence (what now makes it correct)" or
            "ID: PERSISTS: why it is still wrong" (then also list it in your report as
            `ID | MUST FIX|SHOULD FIX | ...`). New findings go in the report, not here.
        summary: One sentence on the re-review.

    Returns:
        {"ok": True, ...} when accepted, or {"ok": False, "error": ...}: nothing was
        recorded; fix what it says and call it again.
    """
    rnd = _round.get()
    decl = parse(verdicts)
    if isinstance(decl, str):
        if rnd is not None:
            rnd.rejected = [decl]
        return {"ok": False, "error": f"veredicto rechazado, nada se registro: {decl}"}
    if rnd is None:
        return {"ok": True, "note": "no es una re-review con findings corregidos: nada que juzgar"}
    found = problems(decl, rnd)
    if found:
        rnd.rejected = found
        return {"ok": False, "error": "veredicto rechazado, nada se registro: "
                + "; ".join(found)}
    rnd.declared, rnd.rejected = decl, []
    return {"ok": True, "recorded": {k: v[0] for k, v in decl.items()},
            "next": "termina con tu reporte (filas de findings + lineas resumen)"}


def render(decl: dict | None) -> str:
    """Veredictos para el reporte. Cada id queda mencionado: el Human Reviewer lo clasifica
    (RESOLVED solo se puede marcar en findings que pasaron por un fix)."""
    if not decl:
        return ""
    lines = ["", "## Findings corregidos: veredicto (finish_review, comprobado contra el diff)",
             ""]
    for fid, (status, why) in decl.items():
        word = "resuelto" if status == RESOLVED else "PERSISTE"
        lines.append(f"- {fid}: {word} — {why}")
    return "\n".join(lines) + "\n"
