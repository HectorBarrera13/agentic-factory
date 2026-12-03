"""Catalogo de drivers de proveedores (ver `base.Driver`).

Agregar un proveedor = un modulo nuevo con su `DRIVER` y una linea en `_MODULES`; el resto
de la fabrica (config, credenciales, construccion del LLM, probe, reintentos, Studio) lo
toma de aqui.
"""

from __future__ import annotations

from . import (
    agy_cli,
    anthropic,
    claude_cli,
    codex_cli,
    gemini,
    ollama,
    openai,
    openai_compatible,
)
from .base import ConnectionProblem, Credentials, Driver, factory_error

# orden = orden en Ajustes
_MODULES = (
    gemini,
    anthropic,
    openai,
    ollama,
    openai_compatible,
    claude_cli,
    agy_cli,
    codex_cli,
)
REGISTRY: dict[str, Driver] = {m.DRIVER.id: m.DRIVER for m in _MODULES}

# Empresas (lo que se elige en Ajustes); los accesos CLI cuelgan de su empresa.
VENDOR_IDS: tuple[str, ...] = tuple(pid for pid, d in REGISTRY.items() if not d.variant_of)
# config de un proyecto nuevo sin [agents]: proveedor y modelo por defecto
DEFAULT_PROVIDER: str = gemini.DRIVER.id
DEFAULT_MODEL: str = gemini.DEFAULT_MODEL
# empresa -> id de ejecucion de su acceso por CLI
CLI_VARIANTS: dict[str, str] = {pid: d.cli_variant for pid, d in REGISTRY.items()
                                if d.cli_variant}

# textos de error comunes a cualquier proveedor
GENERIC_TRANSIENT = ("429", "503", "unavailable", "rate limit", "ratelimit")
GENERIC_ERRORS: dict[str, tuple[str, ...]] = {
    "INVALID_KEY": ("401", "authentication", "invalid api key", "unauthorized",
                    "falta la api key"),
    "QUOTA": ("429", "quota", "rate limit", "ratelimit"),
    "NO_ACCESS": ("403", "404", "not found", "notfound", "permission", "does not exist",
                  "not have access", "no access", "not available"),
}


def get(provider: str) -> Driver:
    try:
        return REGISTRY[provider]
    except KeyError:
        raise factory_error(f"proveedor desconocido: {provider!r}") from None


def transient_markers() -> tuple[str, ...]:
    """Textos de un fallo transitorio: los genericos y los de todos los drivers (el error
    no siempre dice de que proveedor viene)."""
    out = list(GENERIC_TRANSIENT)
    for d in REGISTRY.values():
        out += [m for m in d.transient_markers if m not in out]
    return tuple(out)


def error_markers() -> tuple[tuple[str, tuple[str, ...]], ...]:
    """(tipo, textos) para clasificar un error, en orden de prioridad del tipo."""
    rules = []
    for kind, generic in GENERIC_ERRORS.items():
        texts = list(generic)
        for d in REGISTRY.values():
            texts += [m for m in d.error_markers.get(kind, ()) if m not in texts]
        rules.append((kind, tuple(texts)))
    return tuple(rules)


def retry_hint(text: str) -> int | None:
    """Segundos de espera que pide el error, segun el driver que lo reconozca."""
    for d in REGISTRY.values():
        if d.retry_hint and (hint := d.retry_hint(text)) is not None:
            return hint
    return None


__all__ = [
    "CLI_VARIANTS", "DEFAULT_MODEL", "DEFAULT_PROVIDER", "REGISTRY", "VENDOR_IDS",
    "ConnectionProblem", "Credentials", "Driver", "error_markers", "get", "retry_hint",
    "transient_markers",
]
