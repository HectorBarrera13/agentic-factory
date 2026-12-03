# Repository Map

| Path | Purpose |
|---|---|
| `campusflow/domain.py` | Product entities |
| `campusflow/repository.py` | SQLite persistence |
| `campusflow/service.py` | Business rules |
| `campusflow/api.py` | HTTP adapter |
| `factory_app/agent.py` | ADK root agent |
| `factory_app/agents.py` | Specialized agents |
| `factory_app/tools.py` | Bounded tools |
| `factory_app/drivers/__init__.py` | Model provider drivers (one module per provider: credentials, ADK model, model list, error knowledge) |
| `factory_app/model_catalog.py` | models.dev catalog: real model names and per-model capabilities (cache + `drivers/catalog_snapshot.json`; refresh with `scripts/update_model_catalog.py`) |
| `factory_app/cli_llm.py` | ADK model adapter over `claude -p` (subscription, no API key; prototype) |
| `factory_app/agy_llm.py` | ADK model adapter over `agy` headless (subscription/login, strict settings) |
| `factory_app/codex_llm.py` | ADK model adapter over `codex exec` (subscription/login, isolated read-only) |
| `factory_app/cli_sessions.py` | One CLI session (`claude_cli`, `agy_cli`, `codex_cli`) per (CR, role): `runs/<CR>/cli-sessions.json` |
| `factory_app/loop_guard.py` | Loop guard per ADK phase: the same tool call repeated without writing gets a question (8th), then stops the phase (12th) |
| `factory_app/prompts.py` | Agent prompts |
| `factory_app/contracts.py` | Structured agent contracts (role/allow/deny/output/stop/escalation) |
| `factory_app/orchestrator.py` | Gates, state machine, evidence, traceability |
| `factory_app/verify_triage.py` | Verification triage: environment/config and pre-existing failures block the run (resumable) instead of spending Coder fix rounds |
| `factory_app/finish_contract.py` | Deterministic Coder round close: `finish_fix` declares each round id resolved (with files) or unresolved (with reason); the engine checks it against the round diff and blocks (`coder_incomplete` / `coder_unresolved`) instead of advancing |
| `factory_app/review_contract.py` | Verifiable re-review: `finish_review` gives one verdict (RESOLVED with file evidence / PERSISTS) per finding the fix round corrected; the engine checks it against the run diff and the report and blocks (`reviewer_incomplete`) instead of opening the gate |
| `factory_app/activity.py` | Live activity stream per run (`runs/<CR>/activity.jsonl`: who works on what) |
| `scripts/_roles.py` | Human role required per gate |
| `scripts/retry_run.py` | New attempt of an ESCALATED / NOT READY run (edited CR, PO signature) |
| `change_requests/` | Work input |
| `scripts/` | Deterministic run/gate helpers |
| `tests/` | Product, factory and eval tests |
| `runs/` | Generated evidence |

Notes:

- `factory_app/workflows.py` (`ParallelAgent`) serves the ADK/`agents-cli` playground. The real
  orchestrator runs Reviewer and Security sequentially, each in its own fresh session, to
  conserve Free Tier quota (course §20.1).
- `factory_app.tools.select_context` discovers product files from the table above (rows with a
  backticked `.py` path) and writes `runs/<CR>/context-manifest.json`; keep that format.
