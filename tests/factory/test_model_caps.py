"""Capacidades por modelo: proveedor > models.dev > prueba, y cada driver traduce el
esfuerzo a su API. Sin red: el catalogo se inyecta."""

from __future__ import annotations

import json

import pytest

from factory_app import drivers, model_catalog, providers
from factory_app.drivers.caps import OptionCap, merge, narrow
from factory_app.drivers.options import effort

CATALOG = {"providers": {
    "anthropic": {"models": {
        "claude-x-5": {"id": "claude-x-5", "name": "Claude X 5", "type": "chat",
                       "release_date": "2026-09-01",
                       "capabilities": {"temperature": False, "reasoning": {
                           "supported": True, "effort": ["low", "medium", "high"],
                           "default": {"type": "effort", "value": "medium"}}}},
        "claude-old": {"id": "claude-old", "name": "Claude Old", "type": "chat",
                       "status": "deprecated", "capabilities": {}},
    }},
    "openai": {"models": {
        "gpt-plain": {"id": "gpt-plain", "name": "GPT Plain", "type": "chat",
                      "capabilities": {"temperature": True,
                                       "reasoning": {"supported": False}}},
    }},
}}


@pytest.fixture
def catalog(monkeypatch):
    monkeypatch.setattr(model_catalog, "data", lambda: CATALOG)
    return CATALOG


# ---------------------------------------------------------------- caps
def test_merge_keeps_the_most_reliable_source_per_option():
    provider = {"effort": OptionCap(True, source="provider")}  # dice que piensa, sin niveles
    catalog = {"effort": OptionCap(True, ("low", "high"), "high", "catalog"),
               "temperature": OptionCap(False, source="catalog")}
    rejected = {"effort": OptionCap(False, source="probe")}
    out = merge(provider, catalog)
    assert out["effort"] == OptionCap(True, ("low", "high"), "high", "provider")
    assert out["temperature"].supported is False
    assert merge(rejected, provider, catalog)["effort"].supported is False  # la prueba manda


def test_narrow_hides_or_trims_and_leaves_unknown_alone():
    opt = effort(("low", "medium", "high", "max"))
    assert narrow(opt, None) is opt and narrow(opt, OptionCap(None)) is opt
    assert narrow(opt, OptionCap(False)) is None
    assert narrow(opt, OptionCap(True, ("low", "max"))).choices == ("default", "low", "max")
    assert narrow(opt, OptionCap(True, ("ultra",))) is None  # ningun nivel en comun


# ---------------------------------------------------------------- models.dev
def test_catalog_translates_models_dev_into_option_caps(catalog):
    caps = model_catalog.caps("anthropic", "claude-x-5")
    assert caps["temperature"] == OptionCap(False, source="catalog")
    assert caps["effort"] == OptionCap(True, ("low", "medium", "high"), "medium", "catalog")
    assert model_catalog.caps("anthropic", "claude-x-5-20260901") == caps  # sufijo de fecha
    assert model_catalog.caps("openai", "gpt-plain")["effort"].supported is False
    assert model_catalog.caps(None, "x") == {} and model_catalog.caps("openai", "nope") == {}
    # los modelos deprecados no se ofrecen
    assert [m["label"] for m in model_catalog.models("anthropic")] == ["Claude X 5"]


def test_catalog_refresh_uses_the_cache_and_survives_without_network(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_HOME", str(tmp_path))
    raw = {"anthropic": {"models": {"m": {"id": "m", "name": "M", "cost": {"input": 1}}}},
           "otro": {"models": {}}}
    calls = []

    def get(url, headers):
        calls.append(headers)
        return 200, {"etag": '"v1"'}, json.dumps(raw).encode()

    assert model_catalog.refresh(get=get) is True
    cached = json.loads((tmp_path / model_catalog.FILE).read_text(encoding="utf-8"))
    assert set(cached["providers"]) == {"anthropic"}  # solo lo que usan los drivers
    assert "cost" not in cached["providers"]["anthropic"]["models"]["m"]
    assert model_catalog.name("anthropic", "m") == "M"
    assert model_catalog.refresh(get=get) is False and len(calls) == 1  # fresca: no descarga

    def offline(url, headers):
        raise OSError("sin red")

    assert model_catalog.refresh(force=True, get=offline) is False
    assert model_catalog.name("anthropic", "m") == "M"  # sigue la cache


def test_the_repo_snapshot_has_every_catalog_provider():
    snap = json.loads(model_catalog.SNAPSHOT.read_text(encoding="utf-8"))
    assert set(model_catalog.wanted()) <= set(snap["providers"])


# ---------------------------------------------------------------- resolucion por modelo
def test_resolution_uses_what_the_model_supports(catalog):
    d = drivers.get("anthropic")
    caps = model_catalog.caps("anthropic", "claude-x-5")
    r = d.resolve({"temperature": 0.3, "effort": "max"}, caps)
    assert r.effective == {}  # sin temperatura en el modelo; "max" no es de sus niveles
    assert r.notes == {"temperature": "este modelo no la admite",
                       "effort": "nivel no disponible para este modelo"}
    r = d.resolve({"effort": "high"}, caps)
    assert r.effective == {"effort": "high"} and "effort" not in r.notes
    # sin datos del modelo se ofrece todo lo del driver (la regla quita la temperatura)
    assert d.resolve({"temperature": 0.3, "effort": "max"}).effective == {"effort": "max"}


def test_model_caps_merges_provider_listing_catalog_and_probe(catalog, monkeypatch):
    from factory_app import probe

    monkeypatch.setattr(providers, "_fetch", lambda p: [
        {"id": "claude-x-5", "label": "Claude X 5",
         "caps": {"effort": OptionCap(True, ("low", "high"), source="provider")}}])
    providers.list_models("anthropic", refresh=True)
    caps = providers.model_caps("anthropic", "claude-x-5")
    assert caps["effort"] == OptionCap(True, ("low", "high"), "medium", "provider")
    assert caps["temperature"].source == "catalog"
    monkeypatch.setattr(probe, "options_supported", lambda p, m: {"effort": False})
    assert providers.model_caps("anthropic", "claude-x-5")["effort"].supported is False


def test_listing_names_models_from_the_catalog_when_the_provider_gives_only_ids(catalog,
                                                                               monkeypatch):
    monkeypatch.setattr(providers, "_fetch", lambda p: [{"id": "gpt-plain", "label": "gpt-plain"}])
    assert providers.list_models("openai", refresh=True)[0]["label"] == "GPT Plain"


# ---------------------------------------------------------------- traduccion por driver
def test_each_driver_sends_effort_its_own_way():
    from factory_app.drivers import anthropic, claude_cli, gemini, openai
    from factory_app.drivers.base import Credentials

    cfg = drivers.get("anthropic").request_config({"effort": "xhigh"})
    assert type(cfg).__name__ == "AnthropicGenerateContentConfig" and cfg.effort == "xhigh"
    cfg = gemini.configure({"effort": "low", "temperature": 0.2})
    assert cfg.thinking_config.thinking_level.value == "LOW" and cfg.temperature == 0.2
    assert gemini.configure({}).thinking_config is None
    _cls, kw = openai.build("gpt-x", Credentials("sk-test", None), {"effort": "high"})
    assert kw["reasoning_effort"] == "high"
    _cls, kw = openai.build("gpt-x", Credentials("sk-test", None), {})
    assert "reasoning_effort" not in kw
    _cls, kw = claude_cli.build("claude-x-5", Credentials(None, None), {"effort": "low"})
    assert kw == {"model": "claude-x-5", "effort": "low"}
    assert anthropic.DRIVER.rules[0].disables == "temperature"


def test_cli_passes_effort_as_a_flag():
    from factory_app.cli_llm import argv

    args = argv("claude", "claude-sonnet-5-5", "sys.md", None, effort="high")
    assert args[args.index("--effort") + 1] == "high"
    assert "--effort" not in argv("claude", "sonnet", "sys.md", None)


def test_anthropic_listing_reports_effort_per_level():
    from factory_app.drivers.anthropic import _caps

    m = {"capabilities": {"effort": {"supported": True, "low": {"supported": True},
                                     "medium": {"supported": True},
                                     "high": {"supported": True},
                                     "max": {"supported": False}}}}
    assert _caps(m)["effort"] == OptionCap(True, ("low", "medium", "high"), source="provider")
    assert _caps({"capabilities": {"effort": {"supported": False}}})["effort"].supported is False
    assert _caps({}) == {}


def test_probe_retries_without_a_rejected_effort(monkeypatch):
    from factory_app import probe

    sent = []

    def run_once(llm, config):
        sent.append(getattr(config, "effort", None))
        if getattr(config, "effort", None):
            raise RuntimeError("effort: unsupported for this model")
        return True

    monkeypatch.setattr(probe, "_run_once", run_once)
    out = probe.probe("anthropic", "claude-z", llm=object(), temperature=None,
                      options={"effort": "high"})
    assert out["status"] == "OK" and sent == ["high", None]
    assert out["options_supported"] == {"effort": False}
