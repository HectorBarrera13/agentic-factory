"""Contrato de los drivers de proveedores: el catalogo sale de un solo sitio y el flujo
(orquestador, agentes, probe, construccion del LLM) no pregunta por proveedores concretos."""

from __future__ import annotations

import io
import tokenize
from pathlib import Path

from factory_app import credentials, drivers, project, providers

CORE = ("orchestrator.py", "agents.py", "probe.py", "models.py", "request_retry.py",
        "services.py", "loop_guard.py", "project.py", "credentials.py",
        "model_catalog.py", "providers.py", "drivers/caps.py", "drivers/options.py",
        "drivers/base.py")


def test_registry_is_the_single_catalog():
    ids = tuple(drivers.REGISTRY)
    assert ids == ("gemini", "anthropic", "openai", "ollama", "openai_compatible",
                   "claude_cli", "agy_cli", "codex_cli")
    assert providers.PROVIDERS is drivers.REGISTRY
    assert project.PROVIDER_IDS == drivers.VENDOR_IDS == providers.VENDOR_IDS
    assert set(credentials.ENV_VARS) == set(ids)
    for pid, d in drivers.REGISTRY.items():
        assert d.id == pid and d.label and callable(d.build) and callable(d.fetch_models)


def test_cli_variants_point_back_to_their_vendor():
    for vendor, variant in drivers.CLI_VARIANTS.items():
        cli = drivers.REGISTRY[variant]
        assert cli.variant_of == vendor and cli.cli and cli.option("temperature") is None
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


# ---------------------------------------------------------------- opciones declaradas
def _opts():
    from factory_app.drivers.options import Option, Rule, temperature

    effort = Option("effort", "Esfuerzo", "choice", default="default",
                    choices=("default", "low", "high"), unset="default")
    rule = Rule("effort", "!=", "default", "temperature", "con esfuerzo no hay temperatura")
    return (temperature(1.0), effort), (rule,)


def test_resolve_clamps_drops_and_explains():
    from factory_app.drivers.options import resolve

    options, rules = _opts()
    r = resolve(options, rules, {"temperature": 1.5})
    assert r.effective == {"temperature": 1.0}  # recortada al rango nativo; effort "default"
    assert r.requested == {"temperature": 1.5, "effort": "default"} and r.notes == {}
    r = resolve(options, rules, {"effort": "high", "top_k": 3})
    assert r.effective == {"effort": "high"}  # la regla quita la temperatura
    assert r.notes == {"temperature": "con esfuerzo no hay temperatura",
                       "top_k": "este proveedor no la admite"}
    r = resolve(options, rules, {"effort": "max"}, unsupported={"temperature"})
    assert r.effective == {}
    assert set(r.notes) == {"effort", "temperature"}


def test_option_specs_are_plain_data_for_studio():
    options, rules = _opts()
    temp, effort = (o.spec() for o in options)
    assert temp["kind"] == "number" and (temp["min"], temp["max"]) == (0.0, 1.0)
    assert [p["value"] for p in temp["presets"]] == [0.0, 0.2, 0.7]
    assert effort["choices"][1] == {"value": "low", "label": "low"} and effort["unset"] == "default"
    assert rules[0].spec()["disables"] == "temperature"


def test_config_validates_options_against_the_driver():
    import pytest
    from pydantic import ValidationError

    from factory_app.project import ProjectConfig

    with pytest.raises(ValidationError, match="fuera de rango"):
        ProjectConfig.model_validate({"agents": {"options": {"temperature": 3}}})
    with pytest.raises(ValidationError, match="debe ser un numero"):
        ProjectConfig.model_validate({"agents": {"roles": {"coder": {
            "options": {"temperature": "alta"}}}}})
    # una opcion que el proveedor no declara se conserva (puede venir de otro) y no se envia
    cfg = ProjectConfig.model_validate({"agents": {
        "provider": "anthropic", "access": "cli", "model": "haiku",
        "options": {"temperature": 0.4}}})
    assert drivers.get("claude_cli").resolve(cfg.agents.options_for("coder")).effective == {}


def test_role_options_inherit_key_by_key():
    from factory_app.project import ProjectConfig

    a = ProjectConfig.model_validate({"agents": {
        "options": {"temperature": 0.5},
        "roles": {"coder": {"options": {"temperature": None}},
                  "reviewer": {"temperature": 0.0}}}}).agents  # formato anterior
    assert a.options_for("coder") == {"temperature": 0.5}  # None = hereda
    assert a.options_for("reviewer") == {"temperature": 0.0}
    assert a.temperature == 0.5 and a.temperature_for("reviewer") == 0.0


def test_probe_records_which_options_the_model_rejected(monkeypatch):
    from factory_app import probe

    sent = []

    def run_once(llm, config):
        sent.append(config.temperature)
        if config.temperature is not None:
            raise RuntimeError("Unsupported value: 'temperature' does not support 0.2")
        return True

    monkeypatch.setattr(probe, "_run_once", run_once)
    out = probe.probe("openai", "o-x", llm=object())
    assert out["status"] == "OK" and sent == [0.2, None]
    assert out["options_supported"] == {"temperature": False}
    assert probe.unsupported_options("openai", "o-x") == {"temperature"}
