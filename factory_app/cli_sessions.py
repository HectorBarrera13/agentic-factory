"""Sesiones de proveedor CLI (`claude_cli`, `agy_cli`) por (CR, rol): `runs/<CR>/cli-sessions.json`.

Con proveedores CLI, cada rol de un CR conversa en UNA sesion del CLI (`--session-id`/`--resume`
en Claude, `--conversation` en Antigravity). Asi, dentro de una fase, cada turno envia solo lo
nuevo (el resultado de la tool) en vez de todo el historial, y entre fases del mismo CR el rol
recuerda lo suyo (el Coder su implement al hacer el fix; el Reviewer su revision previa).
Nunca se comparte entre roles ni entre CRs: un CR nuevo empieza de cero.

El orquestador fija el rol y el run de la fase con `bound(...)` (ContextVar: `asyncio.run`
la copia al task de la fase). Sin binding (probe, playground) el adaptador no persiste nada.

Registro por rol (sin secretos):
  session_id  id de la sesion / conversacion del CLI
  provider    id del driver CLI (`claude_cli`, `agy_cli`, ...)
  model       modelo con el que se creo (otro modelo => sesion nueva)
  phase       huella del primer mensaje de la fase en curso
  sent        cuantos `contents` de ADK de esa fase ya estan en la sesion
  prefix      huella de esos `contents` (si no coincide, se reenvia la fase entera)
  calls, created_at, updated_at
El archivo es artefacto del motor: `write_run_evidence` no deja que un agente lo escriba.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

FILE = "cli-sessions.json"

_binding: ContextVar[tuple[Path, str] | None] = ContextVar("cli_session_binding", default=None)
_resources: ContextVar[dict[str, Any] | None] = ContextVar("cli_session_resources", default=None)
_lock = threading.Lock()


@contextmanager
def bound(run_dir: Path, role: str) -> Iterator[None]:
    """Durante la fase, las llamadas de CLI usan la sesion de `role` en `run_dir`."""
    token = _binding.set((Path(run_dir), role))
    bag: dict[str, Any] = {}
    res_token = _resources.set(bag)
    try:
        yield
    finally:
        for res in list(bag.values()):
            close_sync = getattr(res, "close_sync", None)
            if callable(close_sync):
                try:
                    close_sync()
                except Exception:  # noqa: BLE001
                    pass
        bag.clear()
        _resources.reset(res_token)
        _binding.reset(token)


def current() -> tuple[Path, str] | None:
    return _binding.get()


def get_resource(key: str) -> Any:
    bag = _resources.get()
    return None if bag is None else bag.get(key)


def set_resource(key: str, resource: Any) -> None:
    bag = _resources.get()
    if bag is not None:
        bag[key] = resource


def pop_resource(key: str) -> Any:
    bag = _resources.get()
    return None if bag is None else bag.pop(key, None)


async def aclose() -> None:
    """Cierra limpiamente procesos persistentes de la fase antes de cerrar el loop."""
    bag = _resources.get()
    if not bag:
        return
    items = list(bag.values())
    bag.clear()
    for res in items:
        closer = getattr(res, "aclose", None)
        if callable(closer):
            try:
                await closer()
            except Exception:  # noqa: BLE001
                pass
        else:
            close_sync = getattr(res, "close_sync", None)
            if callable(close_sync):
                try:
                    close_sync()
                except Exception:  # noqa: BLE001
                    pass


def fingerprint(blocks: list[str]) -> str:
    h = hashlib.sha256()
    for block in blocks:
        h.update(block.encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()[:32]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load(run_dir: Path) -> dict:
    path = Path(run_dir) / FILE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def get(run_dir: Path, role: str) -> dict | None:
    record = load(run_dir).get(role)
    return record if isinstance(record, dict) and record.get("session_id") else None


def put(run_dir: Path, role: str, record: dict) -> dict:
    with _lock:
        data = load(run_dir)
        previous = data.get(role) if isinstance(data.get(role), dict) else {}
        same = previous.get("session_id") == record.get("session_id")
        merged = {
            **record,
            "created_at": previous.get("created_at") if same else _now(),
            "updated_at": _now(),
            "calls": (int(previous.get("calls") or 0) if same else 0) + 1,
        }
        data[role] = merged
        run_dir = Path(run_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
        tmp = run_dir / f".{FILE}.tmp"
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(run_dir / FILE)
        return merged


def drop(run_dir: Path, role: str) -> None:
    with _lock:
        data = load(run_dir)
        if data.pop(role, None) is not None:
            (Path(run_dir) / FILE).write_text(json.dumps(data, indent=2), encoding="utf-8")
