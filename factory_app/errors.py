"""Clasificacion unica de los errores de un proveedor de modelos.

Tres preguntas, un solo sitio (antes: `orchestrator._is_transient`, `probe.classify` y
textos sueltos en algunos drivers):

- `classify(exc)`    que tipo de fallo es (`ErrorKind`; lo guarda el probe y lo muestra Studio)
- `is_transient(exc)` si vale la pena reintentar la misma peticion (429/503/529...)
- `retry_hint(exc)`  cuantos segundos pide esperar el proveedor (None = no lo dice)

Primero manda lo que el propio error declara: quien lo lanza a veces sabe exactamente que
paso (un evento `rate_limit_event` del CLI, un `api_error_status`, un HTTP 401) y lo anota
con `mark(...)` o lo trae como `kind` (`ConnectionProblem`). Si no, se reconoce por su texto
con los marcadores genericos y los que declara cada driver. Los codigos numericos (`429`)
solo cuentan como numero completo: "4290 tokens" no es un rate limit.
"""

from __future__ import annotations

import re
from enum import StrEnum
from functools import cache


class ErrorKind(StrEnum):
    """Tipo de fallo. Es `str`: se guarda tal cual en el JSON del probe y lo lee la UI."""

    OK = "OK"
    NO_TOOLS = "NO_TOOLS"  # respondio pero no usa tools (o no soporta function calling)
    INVALID_KEY = "INVALID_KEY"  # clave invalida / sesion del CLI no iniciada o caducada
    QUOTA = "QUOTA"  # sin cuota, rate limit o proveedor sobrecargado
    NO_ACCESS = "NO_ACCESS"  # el modelo no existe o el plan no lo permite
    NO_KEY = "NO_KEY"  # falta la API key (Ajustes > Proveedores)
    NO_URL = "NO_URL"  # falta la URL del servidor
    NO_CLI = "NO_CLI"  # no hay ejecutable del CLI
    UNREACHABLE = "UNREACHABLE"  # no se pudo conectar / tiempo agotado
    ERROR = "ERROR"  # cualquier otro problema


# errores que una sesion nueva del CLI no arreglaria: reanudar fallo por esto, no por la sesion
KEEPS_SESSION = frozenset({ErrorKind.QUOTA, ErrorKind.INVALID_KEY})


def mark(exc: BaseException, kind: ErrorKind | None = None, *,
         transient: bool | None = None, retry_after: int | None = None) -> BaseException:
    """Anota en `exc` lo que quien lo lanza sabe con certeza. Devuelve `exc` (para `raise`)."""
    if kind is not None:
        exc.kind = kind  # type: ignore[attr-defined]
    if transient is not None:
        exc.transient = transient  # type: ignore[attr-defined]
    if retry_after is not None:
        exc.retry_after = retry_after  # type: ignore[attr-defined]
    return exc


# ---------------------------------------------------------------- por texto
def _pattern(markers: tuple[str, ...]) -> re.Pattern[str]:
    parts = [rf"(?<!\d){re.escape(m)}(?!\d)" if m.isdigit() else re.escape(m)
             for m in markers]
    return re.compile("|".join(parts) or r"(?!)")


@cache
def _rules() -> tuple[tuple[ErrorKind, re.Pattern[str]], ...]:
    from . import drivers  # perezoso: drivers.base importa ErrorKind

    return tuple((ErrorKind(kind), _pattern(texts)) for kind, texts in drivers.error_markers())


@cache
def _transient() -> re.Pattern[str]:
    from . import drivers

    return _pattern(drivers.transient_markers())


def _text(exc: BaseException) -> str:
    return f"{type(exc).__name__} {exc}".lower()


def classify_text(text: str) -> ErrorKind:
    """Tipo de fallo segun el texto del error (sin mirar lo que el error declara)."""
    text = text.lower()
    if ("tool" in text or "function" in text) and ("support" in text or "not enabled" in text):
        return ErrorKind.NO_TOOLS
    for kind, pattern in _rules():
        if pattern.search(text):
            return kind
    return ErrorKind.ERROR


# ---------------------------------------------------------------- API
def classify(exc: BaseException) -> ErrorKind:
    kind = getattr(exc, "kind", None)
    if isinstance(kind, str) and kind in ErrorKind.__members__:
        return ErrorKind(kind)
    return classify_text(_text(exc))


def is_transient(exc: BaseException) -> bool:
    declared = getattr(exc, "transient", None)
    if declared is not None:
        return bool(declared)
    return bool(_transient().search(_text(exc)))


def retry_hint(exc: BaseException) -> int | None:
    declared = getattr(exc, "retry_after", None)
    if declared is not None:
        return int(declared)
    from . import drivers

    return drivers.retry_hint(str(exc))
