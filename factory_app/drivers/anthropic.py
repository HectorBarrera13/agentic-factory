"""Anthropic: modelos Claude por la API (AnthropicLlm de ADK). Su acceso por CLI es el
driver `claude_cli`."""

from __future__ import annotations

from typing import Any

from .base import Credentials, Driver, Http, LlmSpec, Options, factory_error, missing_package
from .caps import OptionCap
from .options import Rule, effort, temperature

MODELS_URL = "https://api.anthropic.com/v1/models"
EFFORTS = ("low", "medium", "high", "xhigh", "max")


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
                           "created": m.get("created_at"), "caps": _caps(m)})
        if not data.get("has_more"):
            break
        after = data.get("last_id")
    return models


def _caps(m: dict) -> dict[str, OptionCap]:
    """`capabilities.effort` del listado: si el modelo tiene esfuerzo y cada nivel."""
    e = (m.get("capabilities") or {}).get("effort")
    if not isinstance(e, dict) or not isinstance(e.get("supported"), bool):
        return {}
    levels = tuple(x for x in EFFORTS
                   if isinstance(e.get(x), dict) and e[x].get("supported") is True)
    return {"effort": OptionCap(e["supported"] and bool(levels), levels or None,
                                source="provider")}


def configure(effective: Options) -> Any:
    # el esfuerzo de Claude va en la config propia de ADK (output_config.effort); con
    # esfuerzo ADK no envia la temperatura (la regla de abajo lo avisa en Studio)
    from google.adk.models.anthropic_llm import AnthropicGenerateContentConfig

    return AnthropicGenerateContentConfig(temperature=effective.get("temperature"),
                                          effort=effective.get("effort"))


DRIVER = Driver(
    id="anthropic",
    label="Anthropic",
    description="Modelos Claude por la API de Anthropic o por el CLI de Claude Code "
                "(suscripción).",
    build=build,
    fetch_models=fetch_models,
    needs_key=True,
    options=(temperature(1.0), effort(EFFORTS)),
    rules=(Rule("effort", "!=", "default", "temperature",
                "con esfuerzo, Claude no usa la temperatura"),),
    catalog="anthropic",
    configure=configure,
    key_vars=("ANTHROPIC_API_KEY",),
    cli_variant="claude_cli",
    # RateLimitError lo cubren los textos genericos; 529 = overloaded
    transient_markers=("529", "overloaded"),
    error_markers={"INVALID_KEY": ("invalid x-api-key",), "QUOTA": ("overloaded", "529")},
)
