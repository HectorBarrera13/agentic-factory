# Architecture

## Product

```text
FastAPI adapter
      |
      v
CampusFlowService        <- business rules
      |
      v
SQLiteCampusFlowRepository
      |
      v
SQLite
```

Rules: API does not implement business policy; Repository does not decide business policy; Service coordinates behavior.

## Factory

```text
Change Request -> Intake -> Planner -> HUMAN GATE -> Coder -> Verification
                                                   -> Reviewer + Security
                                                   -> HUMAN REVIEW
                                                   -> Fix / Re-review
                                                   -> HUMAN RELEASE
                                                   -> PR Evidence
```

The Reviewer must inspect requirements, architecture, changed code, tests, verification evidence and actual APIs/dependencies. It must not treat the Coder's own claims as proof.

### Model providers

The flow (orchestrator, agents, probe, Studio) never names a concrete provider. everything provider-specific lives in one driver per runtime id under `factory_app/drivers/`
(`gemini`, `anthropic`, `openai`, `ollama`, `openai_compatible`, `claude_cli`, `agy_cli`, `codex_cli`):

- metadata and credentials (label, key/URL env vars, default URL, CLI command);
- `build(model, credentials, options)` -> the ADK model class and its arguments (the core
  wraps it in the per-request retry);
- `fetch_models(http)` -> the live model list, optionally with what the provider publishes
  about each model (`caps`);
- `options` / `rules`: the model options its API accepts (temperature, effort...) and how
  they interact; `configure(effective)` builds the request config when an option needs more
  than a `GenerateContentConfig` field (e.g. Anthropic `effort`, Gemini `thinking_level`);
- `catalog`: its provider id in models.dev, for real model names and per-model capabilities;
- error knowledge: transient markers, probe error markers and the retry-delay format.

Per-model capabilities (`factory_app/drivers/caps.py`) decide which declared options a model
really accepts and with which levels. Sources, most reliable first: the provider listing,
the models.dev catalog (`factory_app/model_catalog.py`: local cache refreshed daily, with a
trimmed snapshot in the repo as offline floor) and the model probe (a rejection overrides
everything). `providers.model_caps` merges them; agents and Studio use the same resolution,
so what Studio shows is what is sent, and the evidence records requested vs effective
options with the reason for anything dropped.

A vendor with a CLI access points to its variant (Anthropic -> `cli_variant="claude_cli"`,
Google Gemini -> `cli_variant="agy_cli"`); the config stores `provider` + `access` and the
core resolves the runtime id. Adding a provider = a new driver module registered in
`factory_app/drivers/__init__.py`; a new CLI access = a driver with `cli_command` +
`variant_of` and its ADK model class (see `factory_app/cli_llm.py` and
`factory_app/agy_llm.py`). Studio renders options generically from the driver specs.
`tests/factory/test_drivers.py` fails if a core module hard-codes a provider id.
