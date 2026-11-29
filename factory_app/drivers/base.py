"""Contrato de un driver de proveedor de modelos.

Un driver reune TODO lo que la fabrica sabe de un proveedor (o de un acceso de un
proveedor, p. ej. el CLI de Claude): metadatos y credenciales, como construir su LLM de ADK,
como listar sus modelos y como reconocer sus errores. El flujo (orquestador, agentes, probe,
Studio) solo habla con este contrato; no pregunta "¿es Gemini?" en ningun lado.

Los drivers no importan nada pesado al cargarse (SDKs, ADK, la config del proyecto): cada
import va dentro de la funcion que lo usa. Asi `project`, `credentials` y `roles` pueden
leer el catalogo sin ciclos de import.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple, Protocol


class ConnectionProblem(Exception):
    """Fallo al hablar con el proveedor (listar modelos / probar conexion)."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


class Credentials(NamedTuple):
    """Clave y URL ya resueltas (archivo de la UI > entorno real > URL por defecto)."""

    key: str | None
    url: str | None


class Http(Protocol):
    """Lo que un driver necesita para listar modelos; lo implementa `providers`."""

    def get(self, url: str, headers: dict | None = None, params: dict | None = None) -> dict: ...
    def key(self) -> str | None: ...
    def require_key(self) -> str: ...
    def require_url(self) -> str: ...


# (clase BaseLlm de ADK, kwargs del constructor). El core la envuelve con su reintento.
LlmSpec = tuple[type, dict[str, Any]]


@dataclass(frozen=True)
class Driver:
    id: str
    label: str
    description: str
    # construye el LLM de ADK para un modelo con las credenciales resueltas
    build: Callable[[str, Credentials], LlmSpec]
    # modelos de texto que ofrece (lista viva del endpoint, no escrita a mano)
    fetch_models: Callable[[Http], list[dict]]
    needs_key: bool = False
    needs_url: bool = False
    temperature_range: tuple[float, float] = (0.0, 2.0)
    # False: el proveedor no expone temperatura (no se envia aunque este en Ajustes)
    sends_temperature: bool = True
    # credenciales: variables de entorno de respaldo (por prioridad) y URL por defecto
    key_vars: tuple[str, ...] = ()
    url_var: str | None = None
    default_url: str | None = None
    # acceso por CLI: el driver de la empresa apunta a su variante y viceversa
    cli_variant: str | None = None
    variant_of: str | None = None
    cli_command: str | None = None
    # errores: textos que delatan un fallo transitorio (429/503 del SDK) y textos propios
    # de este proveedor por tipo para el probe (INVALID_KEY / QUOTA / NO_ACCESS)
    transient_markers: tuple[str, ...] = ()
    error_markers: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    # segundos que el proveedor pide esperar, leidos del texto del error (None = no dice)
    retry_hint: Callable[[str], int | None] | None = None

    @property
    def cli(self) -> bool:
        """LLM servido por un CLI local con sesion iniciada (sin clave ni URL)."""
        return self.cli_command is not None


# ---------------------------------------------------------------- utilidades compartidas
_RETRY_DELAY_RE = re.compile(r"retryDelay\D*(\d+)s")


def retry_delay_hint(text: str) -> int | None:
    """`RetryInfo.retryDelay` ('20000s') de los errores de google.genai."""
    m = _RETRY_DELAY_RE.search(text)
    return int(m.group(1)) if m else None


def factory_error(message: str) -> Exception:
    from ..roles import FactoryError  # perezoso: roles importa project

    return FactoryError(message)


def missing_package(provider: str, package: str) -> Exception:
    return factory_error(
        f"el proveedor {provider} necesita el paquete {package!r}: ejecuta `uv sync`")


def lite_llm(provider: str) -> type:
    try:
        from google.adk.models.lite_llm import LiteLlm
    except ImportError as exc:  # pragma: no cover - depende del entorno
        raise missing_package(provider, "litellm") from exc
    return LiteLlm


def require_url(provider: str, creds: Credentials) -> str:
    if not creds.url:
        raise factory_error(
            f"falta la URL del servidor para {provider} (Ajustes > Proveedores)")
    return creds.url


# errores de LiteLLM comunes a los proveedores que van por el (OpenAI, Ollama, compatibles)
LITELLM_TRANSIENT = ("serviceunavailable",)
