"""Construye el LLM de ADK para (proveedor, modelo) con el driver del proveedor.

- gemini            -> google.adk Gemini (cliente genai con 1 intento)
- anthropic         -> google.adk AnthropicLlm (API directa de Anthropic)
- openai            -> google.adk LiteLlm("openai/<modelo>")
- ollama            -> google.adk LiteLlm("ollama_chat/<modelo>", api_base=<url>)
- openai_compatible -> google.adk LiteLlm("openai/<modelo>", api_base=<url>)
- claude_cli        -> factory_app.cli_llm.ClaudeCliLlm (`claude -p` con la suscripcion)
- agy_cli           -> factory_app.agy_llm.AgyCliLlm (`agy` headless con la suscripcion)
- codex_cli         -> factory_app.codex_llm.CodexCliLlm (`codex exec` con la suscripcion)

Imports perezosos: el modo fake y la CLI no cargan anthropic/litellm. Las claves salen de
factory_app.credentials (~/.agentic-factory/credentials.json > entorno real como respaldo).

Los SDKs van con 0 reintentos propios: cada modelo se envuelve en `request_retry.RequestRetry`,
que repite la PETICION que choco con un 429/503 (contada en la metrica); el backoff por fase
del orquestador queda para lo que ese reintento no resuelve.
"""

from __future__ import annotations

import types
from collections.abc import Mapping
from functools import cache
from typing import Any

from . import credentials, drivers


@cache
def _retrying(cls: type) -> type:
    from .request_retry import RequestRetry

    return types.new_class(f"Retrying{cls.__name__}", (RequestRetry, cls))


def build_llm(provider: str, model: str, options: Mapping[str, Any] | None = None):
    """LLM de ADK del driver del proveedor, envuelto en el reintento por peticion.
    `options`: opciones ya resueltas (las que el driver traduce al construir, p. ej. flags
    del CLI); las de la peticion van en `Driver.request_config`."""
    driver = drivers.get(provider)  # FactoryError si no existe
    if not model or not model.strip():
        raise drivers.factory_error(f"falta el modelo para el proveedor {provider}")
    credentials.apply_to_env()
    creds = drivers.Credentials(credentials.get_key(provider), credentials.get_url(provider))
    cls, kwargs = driver.build(model, creds, options or {})
    return _retrying(cls)(**kwargs)
