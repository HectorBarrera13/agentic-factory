"""Guarda contra bucles de tools dentro de una fase ADK.

Releer un archivo es normal (antes y despues de editarlo, para comparar). Lo que no es
normal es repetir la MISMA llamada (misma tool, mismos argumentos) muchas veces sin escribir
nada: el modelo esta atascado y gasta cuota sin avanzar (visto con gemini-3.5-flash-lite:
46 lecturas de js/app.js en 40 min).

- Cada escritura exitosa (`write_*`) cuenta como progreso y pone los contadores a cero.
- La llamada numero `ASK_AT` identica desde el ultimo progreso NO se ejecuta: el modelo
  recibe, en su lugar, una pregunta que le pide decidir (escribir, terminar o explicar el
  bloqueo). El contenido ya lo tiene: lo recibio las veces anteriores.
- Si ignora la pregunta y repite la llamada hasta `STOP_AT`, la fase falla con
  `RepeatedToolCalls`: lo escrito en la fase se deshace y el run se puede reanudar (o
  cambiar el modelo en Ajustes).

Fuera de una fase (`phase()` no activo) no hay guarda.
"""

from __future__ import annotations

import contextlib
import json
from contextvars import ContextVar

from . import activity
from .context import project

# 8 llamadas identicas sin escribir nada no se explican por releer para comparar;
# 4 mas tras la pregunta = la ignoro de forma sostenida.
ASK_AT = 8
STOP_AT = 12


class RepeatedToolCalls(Exception):
    """El modelo repitio la misma llamada a tool tras la pregunta de la guarda."""


_counts: ContextVar[dict[str, int] | None] = ContextVar("loop_guard", default=None)


@contextlib.contextmanager
def phase():
    token = _counts.set({})
    try:
        yield
    finally:
        _counts.reset(token)


def _key(tool_name: str, args: dict | None) -> str:
    return tool_name + " " + json.dumps(args or {}, sort_keys=True, ensure_ascii=False)


def _describe(tool_name: str, args: dict | None) -> str:
    target = activity.target_of(args or {})
    return f"{tool_name}({target})" if target else tool_name


def question(tool_name: str, args: dict | None, n: int) -> str:
    call = _describe(tool_name, args)
    return (
        f"PREGUNTA DE LA FABRICA: llevas {n} llamadas identicas a {call} en esta fase sin "
        "escribir ningun archivo, y el resultado no ha cambiado desde la primera (ya lo "
        "tienes en esta conversacion). Esta llamada no se ejecuto. ¿Que te falta para "
        "avanzar? Decide ahora: (1) si ya tienes lo necesario, escribe el archivo; (2) si "
        "la fase esta completa, termina con tu reporte; (3) si estas bloqueado, termina tu "
        "reporte explicando que te bloquea. Repetir esta misma llamada detiene la fase."
    )


def _emit(tool_context, kind: str, tool_name: str, args: dict | None, n: int) -> None:
    try:
        folder = project().run_dir(str(tool_context.state.get("change_id") or ""))
    except ValueError:
        return
    activity.emit(kind, folder, phase=tool_context.state.get("phase"),
                  agent=tool_context.agent_name, tool=tool_name,
                  target=activity.target_of(args or {}), repeats=n)


def before_tool(tool, args: dict, tool_context):
    """Callback ADK previo a la tool: None = ejecutarla; un dict = respuesta en su lugar."""
    counts = _counts.get()
    if counts is None or tool.name.startswith("write_"):
        return None
    key = _key(tool.name, args)
    n = counts[key] = counts.get(key, 0) + 1
    if n >= STOP_AT:
        _emit(tool_context, "tool_loop_stop", tool.name, args, n)
        raise RepeatedToolCalls(
            f"{_describe(tool.name, args)} repetida {n} veces sin escribir nada, tambien "
            "despues de la pregunta de la fabrica: el modelo esta en bucle. Reanuda el run "
            "o cambia el modelo del rol en Ajustes."
        )
    if n >= ASK_AT:
        if n == ASK_AT:
            _emit(tool_context, "tool_loop_question", tool.name, args, n)
        return {"ok": False, "error": "llamada repetida, no ejecutada",
                "question": question(tool.name, args, n)}
    return None


def after_tool(tool, args: dict, tool_context, tool_response):
    """Una escritura exitosa es progreso: los contadores vuelven a cero."""
    counts = _counts.get()
    ok = isinstance(tool_response, dict) and tool_response.get("ok") is True
    if counts is not None and tool.name.startswith("write_") and ok:
        counts.clear()
    return None
