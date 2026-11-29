"""Probe de modelo: ¿este modelo funciona con mi clave/plan y sabe usar tools?

Hace UNA llamada real minima por el mismo camino que los agentes (build_llm + LlmAgent de
ADK) con una tool trivial `ping`. Cuesta pocos tokens. Resultado:

- OK           el modelo respondio y llamo a la tool
- NO_TOOLS     respondio pero no llamo a la tool (o no soporta function calling)
- NO_ACCESS    el modelo no existe o tu plan no lo permite (403/404)
- INVALID_KEY  clave invalida (401)
- QUOTA        sin cuota / rate limit (429)
- ERROR        otro problema (mensaje incluido)

Si una fase real agota la cuota del modelo, `record_runtime_failure` reemplaza el OK guardado
por QUOTA (`source: "run"`): la prueba minima no garantiza la cuota de una fase entera.

Ademas `temperature_supported`: si el proveedor rechaza el parametro temperature, se
reintenta sin el y se marca False (los agentes lo omitiran para ese modelo).
Los resultados se guardan en `~/.agentic-factory/model-probes.json` (sin claves).
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time

from . import credentials, drivers
from .roles import FactoryError

FILE = "model-probes.json"
TIMEOUT = 60.0
PROMPT = "Call the `ping` tool exactly once, then answer with the single word OK."

_lock = threading.Lock()
version = 0  # cambia con cada resultado nuevo o probe iniciado (lo mira el SSE de la UI)
running: set[str] = set()  # claves provider:model con un probe en curso


def _key(provider: str, model: str) -> str:
    return f"{provider}:{model}"


def _path():
    return credentials.home() / FILE


def results() -> dict:
    path = _path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def result(provider: str, model: str) -> dict | None:
    return results().get(_key(provider, model))


def _store(provider: str, model: str, outcome: dict) -> None:
    global version
    with _lock:
        data = results()
        data[_key(provider, model)] = outcome
        path = _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{FILE}.tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(path)
        version += 1


def _mark(provider: str, model: str, active: bool) -> None:
    global version
    with _lock:
        (running.add if active else running.discard)(_key(provider, model))
        version += 1


def latest_ok() -> tuple[str, str] | None:
    """(proveedor, modelo) del probe OK mas reciente: sugerencia para proyectos nuevos."""
    oks = [r for r in results().values() if isinstance(r, dict) and r.get("status") == "OK"]
    if not oks:
        return None
    best = max(oks, key=lambda r: float(r.get("at", 0)))
    return str(best["provider"]), str(best["model"])


def options_supported(provider: str, model: str) -> dict[str, bool]:
    """Opciones probadas con el modelo: True = la acepto, False = la rechazo."""
    hit = result(provider, model) or {}
    out = dict(hit.get("options_supported") or {})
    if "temperature" not in out and hit.get("temperature_supported") is not None:
        out["temperature"] = bool(hit["temperature_supported"])  # resultados anteriores
    return out


def unsupported_options(provider: str, model: str) -> set[str]:
    return {k for k, ok in options_supported(provider, model).items() if ok is False}


def temperature_supported(provider: str, model: str) -> bool | None:
    return options_supported(provider, model).get("temperature")


_SECRET_RE = re.compile(r"\b(sk-[A-Za-z0-9_-]{4}|AIza[0-9A-Za-z_-]{4})[0-9A-Za-z_*.-]{4,}")


def redact(text: str, provider: str | None = None) -> str:
    """Quita claves de mensajes de error (algunos proveedores repiten parte de la clave)."""
    key = credentials.get_key(provider) if provider else None
    if key:
        text = text.replace(key, "***")
    return _SECRET_RE.sub(r"\1***", text)


# ---------------------------------------------------------------- clasificacion
# (tipo, textos): los genericos (HTTP 401/429/404...) mas los que declara cada driver
_RULES = drivers.error_markers()


def is_temperature_error(text: str) -> bool:
    return drivers.options.temperature(2.0).rejected_by(text)


def classify(exc: BaseException) -> str:
    text = f"{type(exc).__name__} {exc}".lower()
    if ("tool" in text or "function" in text) and ("support" in text or "not enabled" in text):
        return "NO_TOOLS"
    for kind, markers in _RULES:
        if any(m in text for m in markers):
            return kind
    return "ERROR"


# ---------------------------------------------------------------- ejecucion
def _run_once(llm, config) -> bool:
    """Devuelve True si el modelo llamo a la tool. Propaga errores del proveedor."""
    from google.adk.agents.llm_agent import LlmAgent
    from google.adk.runners import InMemoryRunner
    from google.genai import types

    called = {"n": 0}

    def ping() -> dict:
        """Health check used to verify tool calling.

        Returns:
            dict: {"pong": True}
        """
        called["n"] += 1
        return {"pong": True}

    agent = LlmAgent(name="ModelProbe", model=llm, instruction=PROMPT, tools=[ping],
                     generate_content_config=config)

    async def go():
        runner = InMemoryRunner(agent=agent, app_name="factory_probe")
        try:
            session = await runner.session_service.create_session(
                app_name=runner.app_name, user_id="probe")
            msg = types.Content(role="user", parts=[types.Part(text="ping")])
            async for _event in runner.run_async(user_id="probe", session_id=session.id,
                                                 new_message=msg):
                if called["n"]:
                    break
        finally:
            await runner.close()

    asyncio.run(asyncio.wait_for(go(), TIMEOUT))
    return called["n"] > 0


def probe(provider: str, model: str, llm=None, temperature: float | None = 0.2,
          options: dict | None = None) -> dict:
    """Prueba (proveedor, modelo) y guarda el resultado. `llm` inyectable en tests.

    Envia las opciones por defecto del driver (y `options` encima); `temperature=None` la
    quita. Si el proveedor rechaza una opcion, se reintenta sin ella y queda marcada como no
    admitida por ese modelo (los agentes dejaran de enviarla)."""
    from .models import build_llm
    from .providers import model_caps

    driver = drivers.get(provider)
    asked = {**(options or {})}
    if temperature is not None:
        asked.setdefault("temperature", temperature)
    # lo que el modelo admite segun proveedor/catalogo (sin los rechazos de pruebas
    # anteriores: se vuelve a intentar todo, puede haber cambiado)
    caps = {k: c for k, c in model_caps(provider, model).items() if c.source != "probe"}
    effective = driver.resolve(asked, caps).effective
    if temperature is None:
        effective.pop("temperature", None)
    _mark(provider, model, True)
    try:
        return _probe(provider, model, llm, effective, build_llm)
    finally:
        _mark(provider, model, False)


def _probe(provider, model, llm, effective, build_llm) -> dict:
    started = time.time()
    driver = drivers.get(provider)
    sending = dict(effective)
    tested = {k: True for k in sending}
    responded = False  # solo si el modelo contesto sabemos algo de sus opciones
    try:
        llm = llm if llm is not None else build_llm(provider, model, sending)
        while True:
            try:
                called = _run_once(llm, driver.request_config(sending))
                break
            except Exception as exc:  # noqa: BLE001 - se clasifica para la UI
                rejected = next((k for k in sending
                                 if (o := driver.option(k)) and o.rejected_by(str(exc))), None)
                if rejected is None:
                    raise
                tested[rejected] = False
                sending.pop(rejected)
        responded = True
        status, message = ("OK", "responde y usa tools") if called else (
            "NO_TOOLS", "respondio sin llamar a la tool: no sirve para los agentes")
    except FactoryError as exc:
        status, message = classify(exc), str(exc)
        if status == "ERROR":
            status = "INVALID_KEY" if "api key" in str(exc).lower() else "ERROR"
    except TimeoutError:
        status, message = "ERROR", f"sin respuesta en {int(TIMEOUT)} s"
    except Exception as exc:  # noqa: BLE001
        status, message = classify(exc), f"{type(exc).__name__}: {str(exc)[:300]}"
    supported = tested if responded else {}
    outcome = {
        "provider": provider,
        "model": model,
        "status": status,
        "message": redact(message, provider),
        "temperature_supported": supported.get("temperature"),
        "options_supported": supported,
        "at": time.time(),
        "seconds": round(time.time() - started, 1),
    }
    _store(provider, model, outcome)
    return outcome


def record_runtime_failure(provider: str, model: str, phase: str, exc: BaseException) -> dict:
    """Una fase real fallo por cuota/rate limit con este modelo: el resultado guardado deja
    de ser OK (la prueba minima puede pasar con un limite por minuto que la fase agota)."""
    status = classify(exc)
    if status not in {"QUOTA", "ERROR"}:
        status = "QUOTA"
    outcome = {
        "provider": provider,
        "model": model,
        "status": status,
        "message": redact(
            f"fallo en una fase real ({phase}, {time.strftime('%H:%M')}): "
            f"{type(exc).__name__}: {str(exc)[:240]}",
            provider,
        ),
        "temperature_supported": temperature_supported(provider, model),
        "options_supported": options_supported(provider, model),
        "source": "run",
        "at": time.time(),
        "seconds": 0,
    }
    _store(provider, model, outcome)
    return outcome


def probe_in_background(pairs: list[tuple[str, str]], max_age: float = 3600,
                        options=None) -> list[str]:
    """Prueba en un hilo los pares sin un resultado OK reciente (los fallos se reintentan:
    pudo cambiar la clave, el plan o el servidor). `options(provider, model)`: las opciones
    configuradas a probar. Devuelve las claves lanzadas."""
    now = time.time()

    def fresh(hit: dict | None) -> bool:
        return bool(hit) and hit.get("status") == "OK" and now - float(hit.get("at", 0)) <= max_age

    pending = [(p, m) for p, m in pairs if _key(p, m) not in running and not fresh(result(p, m))]

    def work():
        for p, m in pending:
            if options is None:
                probe(p, m)
            else:
                probe(p, m, options=options(p, m))

    if pending:
        threading.Thread(target=work, daemon=True, name="model-probe").start()
    return [_key(p, m) for p, m in pending]
