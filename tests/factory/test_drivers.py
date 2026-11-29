"""Contrato de los drivers de proveedores: el catalogo sale de un solo sitio y el flujo
(orquestador, agentes, probe, construccion del LLM) no pregunta por proveedores concretos."""

from __future__ import annotations

import io
import tokenize
from pathlib import Path

from factory_app import credentials, drivers, project, providers

CORE = ("orchestrator.py", "agents.py", "probe.py", "models.py", "request_retry.py",
        "services.py", "loop_guard.py", "project.py", "credentials.py")


def test_registry_is_the_single_catalog():
    ids = tuple(drivers.REGISTRY)
    assert ids == ("gemini", "anthropic", "openai", "ollama", "openai_compatible",
                   "claude_cli")
    assert providers.PROVIDERS is drivers.REGISTRY
    assert project.PROVIDER_IDS == drivers.VENDOR_IDS == providers.VENDOR_IDS
    assert set(credentials.ENV_VARS) == set(ids)
    for pid, d in drivers.REGISTRY.items():
        assert d.id == pid and d.label and callable(d.build) and callable(d.fetch_models)


def test_cli_variants_point_back_to_their_vendor():
    for vendor, variant in drivers.CLI_VARIANTS.items():
        cli = drivers.REGISTRY[variant]
        assert cli.variant_of == vendor and cli.cli and not cli.sends_temperature
    assert all(d.variant_of in drivers.REGISTRY for d in drivers.REGISTRY.values()
               if d.variant_of)


def test_error_markers_keep_every_provider_text():
    # los textos que antes estaban escritos a mano en el orquestador y el probe
    transient = {"429", "503", "resource_exhausted", "unavailable", "high demand",
                 "rate limit", "ratelimit", "529", "overloaded", "serviceunavailable"}
    assert transient <= set(drivers.transient_markers())
    rules = dict(drivers.error_markers())
    assert [k for k, _ in drivers.error_markers()] == ["INVALID_KEY", "QUOTA", "NO_ACCESS"]
    assert {"api key not valid", "invalid_api_key", "incorrect api key",
            "invalid x-api-key"} <= set(rules["INVALID_KEY"])
    assert {"resource_exhausted", "insufficient_quota", "overloaded", "529"} <= set(
        rules["QUOTA"])
    assert "model_not_found" in rules["NO_ACCESS"]


def test_retry_hint_is_read_by_the_driver_that_knows_the_format():
    assert drivers.retry_hint("429 RESOURCE_EXHAUSTED ... 'retryDelay': '37s'") == 37
    assert drivers.retry_hint("litellm.RateLimitError: slow down") is None


def test_the_core_never_names_a_provider():
    """Un `"gemini"` (o cualquier id) escrito en el core es conocimiento de proveedor fuera
    de su driver. Docstrings y comentarios pueden nombrarlos; el codigo no."""
    folder = Path(providers.__file__).parent
    ids = set(drivers.REGISTRY)
    found = []
    for name in CORE:
        source = (folder / name).read_text(encoding="utf-8")
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type == tokenize.STRING and tok.string.strip("\"'") in ids:
                found.append(f"{name}:{tok.start[0]} {tok.string}")
    assert found == []
