"""OpenAI: modelos GPT por la API, via LiteLLM de ADK."""

from __future__ import annotations

from .base import (
    LITELLM_TRANSIENT,
    Credentials,
    Driver,
    Http,
    LlmSpec,
    Options,
    factory_error,
    lite_llm,
    reasoning,
)
from .options import effort, temperature

MODELS_URL = "https://api.openai.com/v1/models"
# Modelos de OpenAI que no sirven para agentes de texto.
EXCLUDE = ("embedding", "tts", "whisper", "dall-e", "image", "moderation", "realtime",
           "audio", "transcribe", "search", "davinci", "babbage", "sora")


def build(model: str, creds: Credentials, options: Options) -> LlmSpec:
    cls = lite_llm("openai")
    if not creds.key:
        raise factory_error("falta la API key de OpenAI (Ajustes > Proveedores)")
    return cls, {"model": f"openai/{model}", "api_key": creds.key, "num_retries": 0,
                 **reasoning(options)}


def fetch_models(http: Http) -> list[dict]:
    data = http.get(MODELS_URL, {"Authorization": f"Bearer {http.require_key()}"})
    return [
        {"id": m["id"], "label": m["id"], "created": m.get("created")}
        for m in data.get("data", [])
        if not any(x in m["id"].lower() for x in EXCLUDE)
    ]


DRIVER = Driver(
    id="openai",
    label="OpenAI",
    description="Modelos GPT por la API de OpenAI o Codex CLI (`codex`).",
    build=build,
    fetch_models=fetch_models,
    needs_key=True,
    options=(temperature(2.0),
             effort(("none", "minimal", "low", "medium", "high", "xhigh", "max"))),
    catalog="openai",
    key_vars=("OPENAI_API_KEY",),
    cli_variant="codex_cli",
    transient_markers=LITELLM_TRANSIENT,
    error_markers={"INVALID_KEY": ("invalid_api_key", "incorrect api key"),
                   "QUOTA": ("insufficient_quota",),
                   "NO_ACCESS": ("model_not_found",)},
)
