"""Catalogo de modelos de models.dev: nombre real y capacidades de cada modelo.

models.dev es la base abierta (MIT) que usan OpenCode y otras herramientas multi-modelo.
Su API v2 trae por modelo `name`, `type`, `status` y `capabilities` (`reasoning` con sus
niveles de esfuerzo, `temperature`...). Aqui se usa como la SEGUNDA fuente de capacidades:
lo que publique el proveedor manda y la prueba del modelo confirma (ver drivers/caps.py).

Orden de lectura (como OpenCode): cache local (`~/.agentic-factory/model-catalog.json`,
refrescada como mucho cada 24 h) > copia recortada en el repo
(`drivers/catalog_snapshot.json`, `scripts/update_model_catalog.py` la regenera). Sin red
todo sigue funcionando con la copia. Solo es un GET publico: no se envia nada del usuario.

Solo se guardan los proveedores que algun driver referencia (`Driver.catalog`).
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

from . import credentials, drivers
from .drivers.caps import ModelCaps, OptionCap

URL = "https://models.dev/experimental/v2.0/api.json"
FILE = "model-catalog.json"
SNAPSHOT = Path(drivers.__file__).parent / "catalog_snapshot.json"
MAX_AGE = 24 * 3600
TIMEOUT = 15.0

log = logging.getLogger(__name__)
_lock = threading.Lock()
_loaded: tuple[float, dict] | None = None  # (mtime del archivo leido, datos)
_refreshing = False


def _cache_path() -> Path:
    return credentials.home() / FILE


def wanted() -> tuple[str, ...]:
    """Proveedores de models.dev que usan los drivers."""
    return tuple(sorted({d.catalog for d in drivers.REGISTRY.values() if d.catalog}))


# ---------------------------------------------------------------- recorte (cache y copia)
def _trim_model(m: dict) -> dict:
    caps = m.get("capabilities") or {}
    keep = {k: caps[k] for k in ("reasoning", "temperature", "tools") if k in caps}
    return {k: v for k, v in {
        "id": m.get("id"), "name": m.get("name"), "type": m.get("type"),
        "family": m.get("family"), "status": m.get("status"),
        "release_date": m.get("release_date"), "capabilities": keep,
    }.items() if v is not None}


def trim(raw: dict, providers: tuple[str, ...] | None = None) -> dict:
    """Solo lo que la fabrica usa, de los proveedores que referencian sus drivers."""
    providers = providers or wanted()
    out = {}
    for pid in providers:
        p = raw.get(pid)
        if isinstance(p, dict) and isinstance(p.get("models"), dict):
            out[pid] = {"models": {mid: _trim_model(m) for mid, m in p["models"].items()
                                   if isinstance(m, dict)}}
    return out


# ---------------------------------------------------------------- lectura
def _read(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def data() -> dict:
    """Catalogo recortado: la cache si existe y es valida, si no la copia del repo."""
    global _loaded
    for path in (_cache_path(), SNAPSHOT):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        with _lock:
            if _loaded and _loaded[0] == mtime and _loaded[1].get("_path") == str(path):
                return _loaded[1]
        got = _read(path)
        if got and isinstance(got.get("providers"), dict):
            got["_path"] = str(path)
            with _lock:
                _loaded = (mtime, got)
            return got
    return {"providers": {}}


_DATE = re.compile(r"-\d{8}$")


def entry(provider: str | None, model_id: str) -> dict | None:
    """Modelo del catalogo (tambien con sufijo de fecha `-20251001` quitado)."""
    if not provider:
        return None
    models = data()["providers"].get(provider, {}).get("models", {})
    return models.get(model_id) or models.get(_DATE.sub("", model_id))


def caps(provider: str | None, model_id: str) -> ModelCaps:
    """Capacidades del catalogo en el vocabulario de las opciones (`effort`, `temperature`)."""
    m = entry(provider, model_id)
    if not m:
        return {}
    c = m.get("capabilities") or {}
    out: ModelCaps = {}
    if isinstance(c.get("temperature"), bool):
        out["temperature"] = OptionCap(c["temperature"], source="catalog")
    r = c.get("reasoning")
    if isinstance(r, dict) and "supported" in r:
        levels = tuple(x for x in r.get("effort") or () if isinstance(x, str) and x != "default")
        default = (r.get("default") or {}).get("value") if isinstance(r.get("default"), dict) \
            else None
        # razona pero sin niveles (solo encendido/apagado o presupuesto): no hay esfuerzo
        out["effort"] = OptionCap(bool(r["supported"] and levels), levels or None,
                                  default if isinstance(default, str) else None, "catalog")
    return out


def name(provider: str | None, model_id: str) -> str | None:
    m = entry(provider, model_id)
    return str(m["name"]) if m and m.get("name") else None


def models(provider: str | None) -> list[dict]:
    """Modelos de chat vigentes del proveedor (para accesos sin listado, p. ej. un CLI)."""
    if not provider:
        return []
    out = []
    for mid, m in data()["providers"].get(provider, {}).get("models", {}).items():
        if m.get("type", "chat") != "chat" or m.get("status") == "deprecated":
            continue
        out.append({"id": mid, "label": m.get("name") or mid,
                    "created": m.get("release_date")})
    return out


# ---------------------------------------------------------------- refresco
def refresh(force: bool = False, get: Any = None) -> bool:
    """Descarga el catalogo si la cache tiene mas de 24 h. `get(url, headers) -> (status,
    headers, body)` inyectable en tests. Devuelve True si cambio. Nunca lanza."""
    path = _cache_path()
    current = _read(path)
    if not force and current and time.time() - float(current.get("fetched_at", 0)) < MAX_AGE:
        return False
    try:
        get = get or _http_get
        headers = {"If-None-Match": current["etag"]} if current and current.get("etag") else {}
        status, resp_headers, body = get(URL, headers)
        if status == 304 and current:
            current["fetched_at"] = time.time()
            _write(path, current)
            return False
        if status != 200:
            raise RuntimeError(f"HTTP {status}")
        fresh = {"source": URL, "etag": resp_headers.get("etag"), "fetched_at": time.time(),
                 "providers": trim(json.loads(body))}
    except Exception as exc:  # noqa: BLE001 - sin red se sigue con la copia
        log.info("models.dev no disponible (%s): se usa la copia local", exc)
        return False
    _write(path, fresh)
    return True


def refresh_in_background() -> None:
    global _refreshing
    with _lock:
        if _refreshing:
            return
        _refreshing = True

    def work():
        global _refreshing
        try:
            refresh()
        finally:
            _refreshing = False

    threading.Thread(target=work, daemon=True, name="model-catalog").start()


def _write(path: Path, payload: dict) -> None:
    payload = {k: v for k, v in payload.items() if k != "_path"}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{FILE}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _http_get(url: str, headers: dict) -> tuple[int, dict, bytes]:
    import httpx

    r = httpx.get(url, headers={"User-Agent": "agentic-factory", **headers}, timeout=TIMEOUT,
                  follow_redirects=True)
    return r.status_code, {k.lower(): v for k, v in r.headers.items()}, r.content
