"""Google Gemini: Gemini Developer API (Google AI Studio) con el cliente genai de ADK."""

from __future__ import annotations

from typing import Any

from .base import Credentials, Driver, Http, LlmSpec, Options, retry_delay_hint
from .caps import OptionCap
from .options import effort, temperature

MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"
# modelo de un proyecto nuevo (Gemini es el proveedor por defecto de la fabrica)
DEFAULT_MODEL = "gemini-3.8-flash"


def build(model: str, creds: Credentials, options: Options) -> LlmSpec:
    # la clave llega por el entorno (credentials.apply_to_env), como la lee google.genai
    from google.adk.models.google_llm import Gemini
    from google.genai import types

    # 1 intento: reintenta el core (por peticion) y, detras, el orquestador
    return Gemini, {"model": model, "retry_options": types.HttpRetryOptions(attempts=1)}


def fetch_models(http: Http) -> list[dict]:
    key, models, token = http.require_key(), [], None
    for _ in range(20):  # paginado
        params = {"pageSize": 1000, **({"pageToken": token} if token else {})}
        data = http.get(MODELS_URL, {"x-goog-api-key": key}, params)
        for m in data.get("models", []):
            if "generateContent" not in m.get("supportedGenerationMethods", []):
                continue
            mid = str(m.get("name", "")).removeprefix("models/")
            models.append({"id": mid, "label": m.get("displayName") or mid, "caps": _caps(m)})
        token = data.get("nextPageToken")
        if not token:
            break
    return models


def _caps(m: dict) -> dict[str, OptionCap]:
    """Lo que la API publica del modelo: si piensa (`thinking`) y si tiene temperatura
    (`temperature`/`maxTemperature`). Los niveles de esfuerzo no los publica: catalogo."""
    out = {}
    if isinstance(m.get("thinking"), bool):
        out["effort"] = OptionCap(m["thinking"], source="provider")
    if "temperature" in m or "maxTemperature" in m:
        out["temperature"] = OptionCap(True, source="provider")
    return out


def configure(effective: Options) -> Any:
    from google.genai import types

    thinking = None
    if "effort" in effective:  # Gemini 3: nivel de razonamiento
        thinking = types.ThinkingConfig(thinking_level=types.ThinkingLevel(
            str(effective["effort"]).upper()))
    return types.GenerateContentConfig(temperature=effective.get("temperature"),
                                       thinking_config=thinking)


DRIVER = Driver(
    id="gemini",
    label="Google Gemini",
    description="Gemini Developer API (Google AI Studio) o Antigravity CLI (`agy`).",
    build=build,
    fetch_models=fetch_models,
    needs_key=True,
    options=(temperature(2.0), effort(("minimal", "low", "medium", "high"))),
    catalog="google",
    configure=configure,
    key_vars=("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    cli_variant="agy_cli",
    transient_markers=("resource_exhausted", "high demand"),
    error_markers={"INVALID_KEY": ("api key not valid",), "QUOTA": ("resource_exhausted",)},
    retry_hint=retry_delay_hint,
)
