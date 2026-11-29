"""Credenciales de proveedores de modelos, fuera de cualquier proyecto.

`~/.agentic-factory/credentials.json` (o `FACTORY_HOME`): por proveedor `api_key` y, para
servidores locales, `url`. Reglas:
- Lo configurado en la UI (el archivo) MANDA. Una variable de entorno real solo se usa como
  respaldo cuando la UI no tiene valor para ese proveedor (util en CI o en la CLI). No hay
  `.env`: la configuracion se hace en Factory Studio > Ajustes > Proveedores.
- La clave nunca se devuelve: `status()` solo dice si hay, de donde viene y sus 4 ultimos.
- `apply_to_env()` deja las claves del archivo en el entorno del proceso (los SDK las leen
  de ahi), por encima de una variable real; al borrar la clave de la UI se restaura la real.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from .roles import FactoryError

FILE = "credentials.json"

# proveedor -> (variables de clave por prioridad, variable de url)
ENV_VARS: dict[str, tuple[tuple[str, ...], str | None]] = {
    "gemini": (("GEMINI_API_KEY", "GOOGLE_API_KEY"), None),
    "anthropic": (("ANTHROPIC_API_KEY",), None),
    "openai": (("OPENAI_API_KEY",), None),
    "ollama": ((), "OLLAMA_HOST"),
    "openai_compatible": (("OPENAI_COMPATIBLE_API_KEY",), "OPENAI_COMPATIBLE_BASE_URL"),
    # sin clave ni URL: usa el login del CLI `claude` (suscripcion)
    "claude_cli": ((), None),
}
DEFAULT_URLS = {"ollama": "http://localhost:11434"}

_lock = threading.Lock()
# variables que pusimos nosotros desde el archivo (no son "reales" del entorno)
_applied: dict[str, str] = {}
# valor real que habia antes de que el archivo lo reemplazara (None = no existia)
_original: dict[str, str | None] = {}


def home() -> Path:
    return Path(os.environ.get("FACTORY_HOME") or Path.home() / ".agentic-factory")


def _path() -> Path:
    return home() / FILE


def _known(provider: str) -> None:
    if provider not in ENV_VARS:
        raise FactoryError(f"proveedor desconocido: {provider!r}")


def _read() -> dict:
    path = _path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(data: dict) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{FILE}.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)  # POSIX; en Windows el perfil del usuario ya restringe el acceso
    except OSError:  # pragma: no cover
        pass
    tmp.replace(path)


def _env_value(var: str) -> str | None:
    """Valor real del entorno (ignora lo que pusimos desde el archivo)."""
    value = os.environ.get(var)
    if value and var in _applied and _applied[var] == value:
        return _original.get(var) or None
    return value or None


def _validate_url(url: str) -> str:
    url = url.strip().rstrip("/")
    if not (url.startswith("http://") or url.startswith("https://")):
        raise FactoryError("la URL debe empezar con http:// o https://")
    return url


def get_key(provider: str) -> str | None:
    """Clave de la UI; si no hay, la de una variable de entorno real (respaldo)."""
    _known(provider)
    if saved := (_read().get(provider) or {}).get("api_key"):
        return saved
    for var in ENV_VARS[provider][0]:
        if value := _env_value(var):
            return value
    return None


def get_url(provider: str) -> str | None:
    _known(provider)
    if saved := (_read().get(provider) or {}).get("url"):
        return saved
    var = ENV_VARS[provider][1]
    if var and (value := _env_value(var)):
        return value.rstrip("/")
    return DEFAULT_URLS.get(provider)


def _source(provider: str, field: str) -> str:
    if (_read().get(provider) or {}).get(field):
        return "file"
    keys, url_var = ENV_VARS[provider]
    names = keys if field == "api_key" else ((url_var,) if url_var else ())
    return "env" if any(_env_value(v) for v in names) else "none"


def status(provider: str) -> dict:
    """Estado sin secretos: configurado, origen, 4 ultimos caracteres y url."""
    _known(provider)
    key = get_key(provider)
    return {
        "has_key": bool(key),
        "key_source": _source(provider, "api_key"),
        "last4": key[-4:] if key and len(key) >= 8 else ("••••" if key else None),
        "url": get_url(provider),
        "url_source": _source(provider, "url"),
    }


def save(provider: str, api_key: str | None = None, url: str | None = None) -> dict:
    _known(provider)
    keys, url_var = ENV_VARS[provider]
    with _lock:
        data = _read()
        entry = dict(data.get(provider) or {})
        if api_key is not None:
            if not keys:
                raise FactoryError(f"{provider} no usa API key")
            api_key = api_key.strip()
            if not api_key or any(c.isspace() for c in api_key):
                raise FactoryError("API key vacia o con espacios")
            entry["api_key"] = api_key
        if url is not None:
            if not url_var:
                raise FactoryError(f"{provider} no usa URL")
            entry["url"] = _validate_url(url)
        data[provider] = entry
        _write(data)
    apply_to_env()
    return status(provider)


def delete_key(provider: str) -> dict:
    _known(provider)
    if _source(provider, "api_key") == "env":
        raise FactoryError("no hay clave guardada en la UI: la actual viene de una variable de "
                           "entorno (respaldo) y se cambia ahi")
    with _lock:
        data = _read()
        entry = dict(data.get(provider) or {})
        entry.pop("api_key", None)
        data[provider] = entry
        _write(data)
    apply_to_env()
    return status(provider)


def apply_to_env() -> None:
    """Expone las claves/URLs del archivo en el entorno del proceso (los SDK leen de ahi).

    El archivo gana a una variable real (se recuerda su valor y se restaura si el valor de la
    UI se borra). Gemini: la clave se pone en todos sus alias, porque google-genai prefiere
    GOOGLE_API_KEY si esta definida."""
    data = _read()
    with _lock:
        for provider, (keys, url_var) in ENV_VARS.items():
            entry = data.get(provider) or {}
            pairs = [(var, entry.get("api_key")) for var in keys]
            if url_var:
                pairs.append((url_var, entry.get("url")))
            for var, value in pairs:
                current = os.environ.get(var)
                ours = var in _applied and _applied[var] == current
                if value:
                    if not ours:
                        _original[var] = current
                    os.environ[var] = value
                    _applied[var] = value
                elif ours:
                    previous = _original.pop(var, None)
                    _applied.pop(var, None)
                    if previous:
                        os.environ[var] = previous
                    else:
                        os.environ.pop(var, None)
