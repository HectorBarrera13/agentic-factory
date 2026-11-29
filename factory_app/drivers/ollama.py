"""Ollama: modelos locales servidos por Ollama, via LiteLLM de ADK."""

from __future__ import annotations

from .base import (
    LITELLM_TRANSIENT,
    Credentials,
    Driver,
    Http,
    LlmSpec,
    Options,
    lite_llm,
    reasoning,
    require_url,
)
from .caps import OptionCap
from .options import effort, temperature


def build(model: str, creds: Credentials, options: Options) -> LlmSpec:
    cls = lite_llm("ollama")
    url = require_url("ollama", creds)
    # LiteLLM convierte reasoning_effort en `think` (gpt-oss recibe el nivel tal cual)
    return cls, {"model": f"ollama_chat/{model}", "api_base": url, "num_retries": 0,
                 **reasoning(options)}


def fetch_models(http: Http) -> list[dict]:
    url = http.require_url()
    data = http.get(f"{url}/api/tags")
    return [{"id": m["name"], "label": m["name"], "caps": _caps(http, url, m["name"])}
            for m in data.get("models", [])]


def _caps(http: Http, url: str, model: str) -> dict[str, OptionCap]:
    """`/api/show` publica `capabilities` (p. ej. "thinking"): si piensa o no."""
    try:
        shown = http.post(f"{url}/api/show", {"model": model})
    except Exception:  # noqa: BLE001 - un modelo sin detalle no rompe el listado
        return {}
    caps = shown.get("capabilities")
    if not isinstance(caps, list):
        return {}
    return {"effort": OptionCap("thinking" in caps, source="provider")}


DRIVER = Driver(
    id="ollama",
    label="Ollama (local)",
    description="Modelos locales servidos por Ollama.",
    build=build,
    fetch_models=fetch_models,
    needs_url=True,
    options=(temperature(2.0), effort(("none", "low", "medium", "high"))),
    url_var="OLLAMA_HOST",
    default_url="http://localhost:11434",
    transient_markers=LITELLM_TRANSIENT,
)
