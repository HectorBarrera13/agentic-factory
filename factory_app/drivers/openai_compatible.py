"""Servidor compatible con OpenAI (LM Studio, vLLM, llama.cpp server...), via LiteLLM."""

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
from .options import effort, temperature


def _v1(url: str) -> str:
    return url if url.endswith("/v1") else f"{url}/v1"


def build(model: str, creds: Credentials, options: Options) -> LlmSpec:
    cls = lite_llm("openai_compatible")
    url = require_url("openai_compatible", creds)
    return cls, {"model": f"openai/{model}", "api_base": _v1(url),
                 "api_key": creds.key or "local", "num_retries": 0, **reasoning(options)}


def fetch_models(http: Http) -> list[dict]:
    key = http.key()
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    data = http.get(f"{_v1(http.require_url())}/models", headers)
    return [{"id": m["id"], "label": m["id"]} for m in data.get("data", [])]


DRIVER = Driver(
    id="openai_compatible",
    label="Servidor compatible con OpenAI",
    description="LM Studio, vLLM, llama.cpp server u otro endpoint /v1 compatible "
                "(clave opcional).",
    build=build,
    fetch_models=fetch_models,
    needs_url=True,
    # sin catalogo ni listado de capacidades: el esfuerzo se ofrece y "Probar" confirma
    options=(temperature(2.0), effort(("none", "low", "medium", "high"))),
    key_vars=("OPENAI_COMPATIBLE_API_KEY",),
    url_var="OPENAI_COMPATIBLE_BASE_URL",
    transient_markers=LITELLM_TRANSIENT,
)
