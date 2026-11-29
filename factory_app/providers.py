"""Proveedores de modelos: catalogo, prueba de conexion y listado dinamico de modelos.

Lo propio de cada proveedor vive en su driver (`factory_app/drivers/`); este modulo es la
fachada que usan Studio, el probe y los agentes: catalogo, HTTP comun (con transporte
inyectable en tests), cache de modelos y capacidades de cada modelo (`model_caps`).

Capacidades de un modelo (que opciones admite y con que niveles), de mas a menos fiable:
lo que publica el proveedor en su listado (guardado en `~/.agentic-factory/model-caps.json`
para que una corrida sin Studio lo vea igual), el catalogo models.dev y la prueba del
modelo (un rechazo manda sobre todo). Studio y los agentes usan la MISMA resolucion: lo que
se muestra es lo que se envia.

El listado sale del endpoint de cada proveedor (no de una lista escrita a mano), asi un
modelo nuevo aparece solo. Solo se habla con el host oficial o con la URL local que puso
el usuario; la clave nunca se registra ni se devuelve.
"""

from __future__ import annotations

import json
import shutil
import threading
import time

import httpx

from . import credentials, drivers, model_catalog
from .drivers import ConnectionProblem, Driver
from .drivers.caps import ModelCaps, OptionCap, from_probe, merge

# compatibilidad: el catalogo es el registro de drivers
ProviderInfo = Driver
PROVIDERS: dict[str, Driver] = drivers.REGISTRY
PROVIDER_IDS = tuple(PROVIDERS)
# Empresas (lo que se elige en Ajustes); los accesos CLI cuelgan de su empresa.
VENDOR_IDS = drivers.VENDOR_IDS


def cli_found(provider: str) -> bool:
    """El ejecutable del CLI (de la empresa o del propio acceso) esta en el PATH."""
    p = info(provider)
    cli = PROVIDERS[p.cli_variant] if p.cli_variant else p
    return bool(cli.cli_command and shutil.which(cli.cli_command))


CACHE_SECONDS = 600
_cache: dict[str, tuple[float, list[dict]]] = {}
_cache_lock = threading.Lock()
# Inyectable en tests (httpx.MockTransport); en uso real queda None.
transport: httpx.BaseTransport | None = None


def info(provider: str) -> Driver:
    return drivers.get(provider)


def _client() -> httpx.Client:
    return httpx.Client(timeout=15.0, transport=transport, follow_redirects=False)


def _get(url: str, headers: dict | None = None, params: dict | None = None) -> dict:
    return _send("GET", url, headers, params=params or {})


def _post(url: str, body: dict, headers: dict | None = None) -> dict:
    return _send("POST", url, headers, json=body)


def _send(method: str, url: str, headers: dict | None, **kw) -> dict:
    try:
        with _client() as client:
            r = client.request(method, url, headers=headers or {}, **kw)
    except httpx.TimeoutException as exc:
        raise ConnectionProblem("UNREACHABLE", "tiempo de espera agotado") from exc
    except httpx.HTTPError as exc:
        raise ConnectionProblem("UNREACHABLE", f"no se pudo conectar: {type(exc).__name__}") \
            from exc
    if r.status_code in (401, 403):
        raise ConnectionProblem("INVALID_KEY", "clave invalida o sin permiso")
    if r.status_code >= 400:
        raise ConnectionProblem("ERROR", f"HTTP {r.status_code}: {r.text[:200]}")
    try:
        return r.json()
    except ValueError as exc:
        raise ConnectionProblem("ERROR", "respuesta no es JSON") from exc


def _require_key(provider: str) -> str:
    key = credentials.get_key(provider)
    if not key:
        raise ConnectionProblem("NO_KEY", "falta la API key")
    return key


def _require_url(provider: str) -> str:
    url = credentials.get_url(provider)
    if not url:
        raise ConnectionProblem("NO_URL", "falta la URL del servidor")
    return url


class _Http:
    """HTTP del proveedor para su driver: credenciales resueltas y errores uniformes."""

    def __init__(self, provider: str):
        self.provider = provider

    def get(self, url: str, headers: dict | None = None, params: dict | None = None) -> dict:
        return _get(url, headers, params)

    def post(self, url: str, body: dict, headers: dict | None = None) -> dict:
        return _post(url, body, headers)

    def catalog_models(self) -> list[dict]:
        return model_catalog.models(info(self.provider).catalog)

    def key(self) -> str | None:
        return credentials.get_key(self.provider)

    def require_key(self) -> str:
        return _require_key(self.provider)

    def require_url(self) -> str:
        return _require_url(self.provider)


def _fetch(provider: str) -> list[dict]:
    return info(provider).fetch_models(_Http(provider))


def list_models(provider: str, refresh: bool = False) -> list[dict]:
    """Modelos de generacion de texto del proveedor (cache 10 min)."""
    info(provider)
    with _cache_lock:
        hit = _cache.get(provider)
        if hit and not refresh and time.time() - hit[0] < CACHE_SECONDS:
            return hit[1]
    driver = info(provider)
    models = []
    for m in _fetch(provider):
        m = dict(m)
        caps = m.pop("caps", None) or {}
        if m.get("label") in (None, "", m["id"]):  # el proveedor no da nombre: catalogo
            m["label"] = model_catalog.name(driver.catalog, m["id"]) or m["id"]
        m["provider_caps"] = caps
        models.append(m)
    if not driver.cli:  # el CLI lista del catalogo: no hay nada propio que guardar
        _store_caps(provider, {m["id"]: m["provider_caps"] for m in models})
    models = [{k: v for k, v in m.items() if k != "provider_caps"} for m in models]
    if not driver.cli:
        models.sort(key=lambda m: m["id"])
    with _cache_lock:
        _cache[provider] = (time.time(), models)
    return models


# ---------------------------------------------------------------- capacidades por modelo
CAPS_FILE = "model-caps.json"
_caps_lock = threading.Lock()


def _caps_path():
    return credentials.home() / CAPS_FILE


def _read_caps() -> dict:
    try:
        data = json.loads(_caps_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _store_caps(provider: str, by_model: dict[str, ModelCaps]) -> None:
    """Lo que publico el proveedor en su ultimo listado (reemplaza el anterior)."""
    with _caps_lock:
        data = _read_caps()
        data[provider] = {mid: {k: c.spec() for k, c in caps.items()}
                          for mid, caps in by_model.items() if caps}
        path = _caps_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{CAPS_FILE}.tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        tmp.replace(path)


def _provider_caps(provider: str, model: str) -> ModelCaps:
    raw = _read_caps().get(provider, {}).get(model) or {}
    out: ModelCaps = {}
    for key, c in raw.items():
        if isinstance(c, dict):
            choices = c.get("choices")
            out[key] = OptionCap(c.get("supported"),
                                 tuple(choices) if isinstance(choices, list) else None,
                                 c.get("default"), "provider")
    return out


def model_caps(provider: str, model: str) -> ModelCaps:
    """Capacidades del modelo para las opciones de su driver: rechazos de la prueba >
    proveedor > catalogo > aceptaciones de la prueba."""
    from .probe import options_supported  # perezoso: probe importa este modulo

    if not model:
        return {}
    rejected, accepted = from_probe(options_supported(provider, model))
    return merge(rejected, _provider_caps(provider, model),
                 model_catalog.caps(info(provider).catalog, model), accepted)


def clear_cache(provider: str | None = None) -> None:
    with _cache_lock:
        if provider:
            _cache.pop(provider, None)
        else:
            _cache.clear()


def test_connection(provider: str) -> dict:
    """Una llamada de listado: dice si la clave/URL funciona y cuantos modelos ve."""
    info(provider)
    try:
        models = list_models(provider, refresh=True)
    except ConnectionProblem as exc:
        return {"ok": False, "kind": exc.kind, "message": str(exc), "models": 0}
    return {"ok": True, "kind": "OK", "message": f"{len(models)} modelos", "models": len(models)}


def effective_temperature(provider: str, value: float | None,
                          supported: bool | None = True) -> float | None:
    """Temperatura que realmente se envia (la resuelve el driver): recortada al rango nativo,
    o None si el proveedor no la expone o el probe detecto que el modelo no la acepta."""
    if value is None:
        return None
    caps = {"temperature": OptionCap(False, source="probe")} if supported is False else {}
    return info(provider).resolve({"temperature": value}, caps).effective.get("temperature")
