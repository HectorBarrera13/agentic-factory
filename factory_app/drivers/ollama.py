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
    require_url,
)
from .options import temperature


def build(model: str, creds: Credentials, options: Options) -> LlmSpec:
    cls = lite_llm("ollama")
    url = require_url("ollama", creds)
    return cls, {"model": f"ollama_chat/{model}", "api_base": url, "num_retries": 0}


def fetch_models(http: Http) -> list[dict]:
    data = http.get(f"{http.require_url()}/api/tags")
    return [{"id": m["name"], "label": m["name"]} for m in data.get("models", [])]


DRIVER = Driver(
    id="ollama",
    label="Ollama (local)",
    description="Modelos locales servidos por Ollama.",
    build=build,
    fetch_models=fetch_models,
    needs_url=True,
    options=(temperature(2.0),),
    url_var="OLLAMA_HOST",
    default_url="http://localhost:11434",
    transient_markers=LITELLM_TRANSIENT,
)
