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

from .options import Option, Resolved, Rule, resolve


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
# opciones ya resueltas (lo que se envia), por clave
Options = Mapping[str, Any]


@dataclass(frozen=True)
class Driver:
    id: str
    label: str
    description: str
    # construye el LLM de ADK para un modelo con las credenciales y opciones resueltas
    build: Callable[[str, Credentials, Options], LlmSpec]
    # modelos de texto que ofrece (lista viva del endpoint, no escrita a mano)
    fetch_models: Callable[[Http], list[dict]]
    needs_key: bool = False
    needs_url: bool = False
    # opciones que admite (temperatura, esfuerzo...) y reglas entre ellas; ver options.py
    options: tuple[Option, ...] = ()
    rules: tuple[Rule, ...] = ()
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

    def option(self, key: str) -> Option | None:
        return next((o for o in self.options if o.key == key), None)

    @property
    def temperature_range(self) -> tuple[float, float] | None:
        """Rango nativo de su temperatura (None = no la expone)."""
        t = self.option("temperature")
        return None if t is None else (t.min or 0.0, t.max or 0.0)

    def resolve(self, requested: Mapping[str, Any],
                unsupported: set[str] | frozenset[str] = frozenset()) -> Resolved:
        return resolve(self.options, self.rules, requested, unsupported)

    def request_config(self, effective: Options) -> Any:
        """`GenerateContentConfig` de ADK con las opciones que van en la peticion."""
        from google.genai import types

        fields = {o.config_field: effective[o.key] for o in self.options
                  if o.config_field and o.key in effective}
        return types.GenerateContentConfig(**fields)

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
