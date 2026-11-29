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

The flow (orchestrator, agents, probe, Studio) never names a concrete provider. Everything
provider-specific lives in one driver per runtime id under `factory_app/drivers/`
(`gemini`, `anthropic`, `openai`, `ollama`, `openai_compatible`, `claude_cli`):

- metadata and credentials (label, key/URL env vars, default URL, CLI command);
- `build(model, credentials)` -> the ADK model class and its arguments (the core wraps it in
  the per-request retry);
- `fetch_models(http)` -> the live model list;
- error knowledge: transient markers, probe error markers and the retry-delay format.

A vendor with a CLI access (Anthropic) points to its variant (`cli_variant="claude_cli"`);
the config stores `provider` + `access` and the core resolves the runtime id. Adding a
provider = a new driver module registered in `factory_app/drivers/__init__.py`.
`tests/factory/test_drivers.py` fails if a core module hard-codes a provider id.
