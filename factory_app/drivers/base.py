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
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple, Protocol

from ..errors import ErrorKind
from .caps import ModelCaps, narrow
from .options import Option, Resolved, Rule, resolve


class ConnectionProblem(Exception):
    """Fallo al hablar con el proveedor (listar modelos / probar conexion)."""

    def __init__(self, kind: ErrorKind | str, message: str):
        super().__init__(message)
        self.kind = ErrorKind(kind)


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
    def post(self, url: str, body: dict, headers: dict | None = None) -> dict: ...
    # modelos del catalogo models.dev para `Driver.catalog` (id, label, caps): para accesos
    # sin endpoint de listado (CLI)
    def catalog_models(self) -> list[dict]: ...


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
    # modelos de texto que ofrece (lista viva del endpoint, no escrita a mano). Cada uno:
    # {"id", "label", "created"?, "caps"?}; `caps` = lo que el proveedor publica del modelo
    # ({opcion: OptionCap}), la fuente mas fiable (ver caps.py)
    fetch_models: Callable[[Http], list[dict]]
    needs_key: bool = False
    needs_url: bool = False
    # opciones que admite (temperatura, esfuerzo...) y reglas entre ellas; ver options.py
    options: tuple[Option, ...] = ()
    rules: tuple[Rule, ...] = ()
    # proveedor en models.dev (nombres y capacidades por modelo); None = no esta ahi
    catalog: str | None = None
    # GenerateContentConfig de la peticion a partir de las opciones efectivas; None = cada
    # opcion con `config_field` va a su campo (lo demas lo traduce `build`)
    configure: Callable[[Options], Any] | None = None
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

    def model_options(self, caps: ModelCaps | None = None) -> tuple[Option, ...]:
        """Sus opciones tal como las admite un modelo (sin las que no tiene, con sus niveles)."""
        caps = caps or {}
        out = (narrow(o, caps.get(o.key)) for o in self.options)
        return tuple(o for o in out if o is not None)

    def resolve(self, requested: Mapping[str, Any], caps: ModelCaps | None = None) -> Resolved:
        """Lo que se envia para `requested` con este driver y (si se sabe) este modelo."""
        caps = caps or {}
        options = self.model_options(caps)
        kept = {o.key: o for o in options}
        out = resolve(options, self.rules, requested)
        declared = {o.key for o in self.options}
        for key in list(out.notes):
            if key not in declared:
                continue
            cap = caps.get(key)
            if key not in kept and out.requested.get(key) == self.option(key).unset:
                del out.notes[key]  # pidio "no enviar": nada que avisar
            elif key not in kept:  # el modelo no la tiene
                out.notes[key] = ("el modelo la rechazo en su prueba"
                                  if cap and cap.source == "probe"
                                  else "este modelo no la admite")
            elif out.notes[key] == "valor no valido para este proveedor" and cap and cap.choices:
                out.notes[key] = "nivel no disponible para este modelo"
        return out

    def request_config(self, effective: Options) -> Any:
        """`GenerateContentConfig` de ADK con las opciones que van en la peticion."""
        if self.configure is not None:
            return self.configure(effective)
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


def require_cli(command: str) -> str:
    """Ruta del ejecutable de un acceso por CLI (`ConnectionProblem` NO_CLI si no esta)."""
    path = shutil.which(command)
    if not path:
        raise ConnectionProblem(ErrorKind.NO_CLI,
                                f"no se encontro el ejecutable `{command}` en el PATH")
    return path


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


def reasoning(options: Options) -> dict:
    """`reasoning_effort` para LiteLLM, que lo traduce a la API de cada proveedor."""
    return {"reasoning_effort": options["effort"]} if "effort" in options else {}


# errores de LiteLLM comunes a los proveedores que van por el (OpenAI, Ollama, compatibles)
LITELLM_TRANSIENT = ("serviceunavailable",)
