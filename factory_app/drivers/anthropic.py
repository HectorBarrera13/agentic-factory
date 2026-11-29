"""Anthropic: modelos Claude por la API (AnthropicLlm de ADK). Su acceso por CLI es el
driver `claude_cli`."""

from __future__ import annotations

from .base import Credentials, Driver, Http, LlmSpec, Options, factory_error, missing_package
from .options import temperature

MODELS_URL = "https://api.anthropic.com/v1/models"


def build(model: str, creds: Credentials, options: Options) -> LlmSpec:
    try:
        from google.adk.models.anthropic_llm import AnthropicLlm
    except ImportError as exc:  # pragma: no cover - depende del entorno
        raise missing_package("anthropic", "anthropic") from exc
    if not creds.key:
        raise factory_error("falta la API key de Anthropic (Ajustes > Proveedores)")
    from anthropic import AsyncAnthropic

    # max_retries=0: reintenta el core (por peticion) y, detras, el orquestador
    return AnthropicLlm, {"model": model,
                          "client": AsyncAnthropic(api_key=creds.key, max_retries=0)}


def fetch_models(http: Http) -> list[dict]:
    key, models, after = http.require_key(), [], None
    for _ in range(20):
        params = {"limit": 1000, **({"after_id": after} if after else {})}
        data = http.get(MODELS_URL, {"x-api-key": key, "anthropic-version": "2023-06-01"},
                        params)
        for m in data.get("data", []):
            models.append({"id": m["id"], "label": m.get("display_name") or m["id"],
                           "created": m.get("created_at")})
        if not data.get("has_more"):
            break
        after = data.get("last_id")
    return models


DRIVER = Driver(
    id="anthropic",
    label="Anthropic",
    description="Modelos Claude por la API de Anthropic o por el CLI de Claude Code "
                "(suscripción).",
    build=build,
    fetch_models=fetch_models,
    needs_key=True,
    options=(temperature(1.0),),
    key_vars=("ANTHROPIC_API_KEY",),
    cli_variant="claude_cli",
    # RateLimitError lo cubren los textos genericos; 529 = overloaded
    transient_markers=("529", "overloaded"),
    error_markers={"INVALID_KEY": ("invalid x-api-key",), "QUOTA": ("overloaded", "529")},
)
