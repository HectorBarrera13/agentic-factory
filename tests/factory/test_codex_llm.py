"""Proveedor `codex_cli`: OpenAI Codex CLI (`codex exec`) como LLM "tonto" de ADK.

Sin CLI real: `codex_llm.spawn` y `codex_cli.run_cli` se reemplazan por falsos que registran
argv/stdin/cwd/env y devuelven eventos JSONL como los de `codex`. FACTORY_HOME apunta a un
temporal (conftest).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from google.adk.models.llm_request import LlmRequest
from google.genai import types

from factory_app import cli_sessions, codex_llm, probe, providers
from factory_app.cli_protocol import CliLlmError
from factory_app.codex_llm import CodexCliLlm, strict_response_schema
from factory_app.drivers import codex_cli as codex_driver
from factory_app.models import build_llm
from factory_app.orchestrator import _is_transient, _retry_hint_seconds

REPO = Path(__file__).resolve().parents[2]

SAMPLE_DEBUG_MODELS = json.dumps({
    "models": [
        {
            "slug": "gpt-6.2-sol",
            "display_name": "GPT-6.2-Sol",
            "visibility": "list",
            "supported_reasoning_levels": [
                {"effort": "low", "description": "Fast"},
                {"effort": "medium", "description": "Balanced"},
                {"effort": "high", "description": "Deep"},
                {"effort": "xhigh", "description": "Extra"},
                {"effort": "max", "description": "Max"},
                {"effort": "ultra", "description": "Auto delegation"},
            ],
            "default_reasoning_level": "low",
        },
        {
            "slug": "gpt-reserve",
            "display_name": "GPT-Reserve",
            "visibility": "hide",
            "supported_reasoning_levels": [{"effort": "medium"}],
            "default_reasoning_level": "medium",
        },
        {
            "slug": "gpt-plain-cli",
            "display_name": "GPT Plain CLI",
            "visibility": "list",
            "supported_reasoning_levels": [],
        },
    ]
})


def _started(thread_id: str = "01a23a60-0000-0000-0000-000000000001") -> dict:
    return {"type": "thread.started", "thread_id": thread_id}


def _msg(payload: dict | str) -> dict:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return {
        "type": "item.completed",
        "item": {"id": "item_0", "type": "agent_message", "text": text},
    }


def _done(inp: int = 120, out: int = 20, cached: int = 40) -> dict:
    return {
        "type": "turn.completed",
        "usage": {
            "input_tokens": inp,
            "cached_input_tokens": cached,
            "output_tokens": out,
        },
    }


class FakeCodexCli:
    """Respuestas en cola (una por turno) y registro de cada llamada."""

    def __init__(self, *turns: list[dict], code: int = 0, stderr: str = ""):
        self.turns = list(turns)
        self.calls: list[dict] = []
        self.code, self.stderr = code, stderr

    async def __call__(self, args, stdin, cwd, env, timeout):
        schema_data = None
        if "--output-schema" in args:
            schema_file = args[args.index("--output-schema") + 1]
            schema_data = json.loads(Path(schema_file).read_text(encoding="utf-8"))
        self.calls.append({
            "args": args,
            "stdin": stdin,
            "cwd": cwd,
            "env": env,
            "timeout": timeout,
            "schema": schema_data,
        })
        events = self.turns.pop(0) if self.turns else []
        return self.code, "\n".join(json.dumps(e) for e in events), self.stderr


@pytest.fixture()
def fake(monkeypatch):
    monkeypatch.setattr(codex_llm, "find_executable", lambda: "codex")

    def install(*turns, **kw):
        cli = FakeCodexCli(*turns, **kw)
        monkeypatch.setattr(codex_llm, "spawn", cli)
        return cli

    return install


def _request(with_tool: bool = True) -> LlmRequest:
    decl = types.FunctionDeclaration(
        name="read_file",
        description="Lee un archivo del repo.",
        parameters_json_schema={
            "type": "object",
            "properties": {
                "relative_path": {"type": "string"},
                "max_lines": {"type": "integer"},
            },
            "required": ["relative_path"],
        },
    )
    config = types.GenerateContentConfig(
        system_instruction="Eres el agente de prueba.",
        tools=[types.Tool(function_declarations=[decl])] if with_tool else None,
    )
    contents = [
        types.Content(role="user", parts=[types.Part(text="Revisa docs/SPEC.md")]),
        types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(
                        name="read_file", args={"relative_path": "docs/SPEC.md"}
                    )
                )
            ],
        ),
        types.Content(
            role="user",
            parts=[
                types.Part(
                    function_response=types.FunctionResponse(
                        name="read_file", response={"content": "hola"}
                    )
                )
            ],
        ),
    ]
    req = LlmRequest(model="gpt-6.2-sol", contents=contents, config=config)
    if with_tool:
        req.tools_dict["read_file"] = object()
    return req


def _run(req: LlmRequest, model: str = "gpt-6.2-sol", effort: str | None = None):
    async def go():
        return [
            r
            async for r in CodexCliLlm(model=model, effort=effort).generate_content_async(req)
        ]

    responses = asyncio.run(go())
    assert len(responses) == 1
    return responses[0]


# ---------------------------------------------------------------- invocacion y aislamiento
def test_codex_runs_isolated_outside_repo_without_api_key(fake, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")  # pragma: allowlist secret
    cli = fake([
        _started(),
        _msg({"kind": "text", "text": "listo", "tool": None, "args": None, "calls": None}),
        _done(),
    ])
    _run(_request(), model="gpt-6.2-sol", effort="high")
    call = cli.calls[0]
    args = call["args"]
    assert args[0] == "codex"
    assert "exec" in args and "--ephemeral" in args
    assert "--skip-git-repo-check" in args and "--ignore-user-config" in args
    assert args[args.index("-s") + 1] == "read-only"
    assert args[args.index("-a") + 1] == "never"
    assert args[args.index("--model") + 1] == "gpt-6.2-sol"
    assert "model_reasoning_effort=high" in args
    assert "mcp_servers={}" in args
    assert "--output-schema" in args and args[-1] == "-"
    # carpeta vacia fuera del repo
    assert Path(call["cwd"]).resolve() != REPO and REPO not in Path(call["cwd"]).resolve().parents
    # usa la suscripcion de Codex, nunca OPENAI_API_KEY
    assert "OPENAI_API_KEY" not in call["env"]


def test_strict_schema_marks_all_properties_required_and_strips_null_optionals(fake):
    req = _request(with_tool=True)
    schema = strict_response_schema(tuple(req.config.tools[0].function_declarations))
    assert schema is not None
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"kind", "text", "tool", "args", "calls"}

    # `max_lines` es opcional: OpenAI strict exige enviarlo como null cuando no aplica
    fake([
        _started(),
        _msg({
            "kind": "tool_call",
            "text": "leo spec",
            "tool": "read_file",
            "args": {"relative_path": "docs/SPEC.md", "max_lines": None},
            "calls": None,
        }),
        _done(100, 15, 30),
    ])
    resp = _run(req)
    text_part, call_part = resp.content.parts
    assert text_part.text == "leo spec"
    fc = call_part.function_call
    assert fc.name == "read_file"
    assert fc.args == {"relative_path": "docs/SPEC.md"}  # `max_lines: None` limpiado
    assert resp.usage_metadata.prompt_token_count == 100
    assert resp.usage_metadata.candidates_token_count == 15
    assert resp.usage_metadata.cached_content_token_count == 30


def test_tool_calls_batch_and_free_text_without_tools(fake):
    fake(
        [
            _started(),
            _msg({
                "kind": "tool_calls",
                "text": None,
                "tool": None,
                "args": None,
                "calls": [
                    {"tool": "read_file", "args": {"relative_path": "a.py", "max_lines": 10}},
                    {"tool": "read_file", "args": {"relative_path": "b.py", "max_lines": None}},
                ],
            }),
            _done(),
        ],
        [_started(), _msg("texto libre sin esquema"), _done()],
    )
    resp = _run(_request(with_tool=True))
    first, second = resp.content.parts
    assert first.function_call.args == {"relative_path": "a.py", "max_lines": 10}
    assert second.function_call.args == {"relative_path": "b.py"}

    free = _run(_request(with_tool=False))
    assert free.content.parts[0].text == "texto libre sin esquema"


# ---------------------------------------------------------------- guardas y errores
@pytest.mark.parametrize(
    "item_type", ["command_execution", "file_change", "mcp_tool_call", "web_search"]
)
def test_native_codex_tool_items_are_rejected(fake, item_type):
    fake([
        _started(),
        {"type": "item.completed", "item": {"id": "i1", "type": item_type}},
        _msg({"kind": "text", "text": "ok", "tool": None, "args": None, "calls": None}),
        _done(),
    ])
    with pytest.raises(CliLlmError, match="herramienta propia"):
        _run(_request())


def test_quota_and_auth_errors_classify_for_orchestrator(fake):
    quota_err = json.dumps({
        "type": "error",
        "status": 429,
        "error": {
            "code": "usage_limit_reached",
            "message": "Usage limit reached for your plan",
            "resets_in_seconds": 900,
        },
    })
    fake([_started(), {"type": "turn.failed", "error": {"message": quota_err}}])
    with pytest.raises(CliLlmError) as exc_info:
        _run(_request())
    assert _is_transient(exc_info.value) is True
    assert _retry_hint_seconds(exc_info.value) == 900


# ---------------------------------------------------------------- sesiones por rol
def test_bound_role_resumes_thread_id_and_sends_only_delta(fake, tmp_path):
    cli = fake(
        [
            _started("tid-role-1"),
            _msg({
                "kind": "tool_call",
                "text": None,
                "tool": "read_file",
                "args": {"relative_path": "docs/SPEC.md", "max_lines": None},
                "calls": None,
            }),
            _done(),
        ],
        [
            _started("tid-role-1"),
            _msg({"kind": "text", "text": "listo", "tool": None, "args": None, "calls": None}),
            _done(),
        ],
    )
    req1 = _request()
    req1.contents = req1.contents[:1]
    with cli_sessions.bound(tmp_path, "planner"):
        _run(req1)
        assert "resume" not in cli.calls[0]["args"]
        assert "--ephemeral" not in cli.calls[0]["args"]
        assert "[instrucciones_del_sistema]" in cli.calls[0]["stdin"]

        # Turno 2 de la misma fase: reanuda `tid-role-1` y envia solo el resultado nuevo
        _run(_request())
        args2 = cli.calls[1]["args"]
        assert "resume" in args2 and "tid-role-1" in args2
        assert "[instrucciones_del_sistema]" not in cli.calls[1]["stdin"]
        assert "[tool_result read_file]" in cli.calls[1]["stdin"]
        assert "Revisa docs/SPEC.md" not in cli.calls[1]["stdin"]
    assert cli_sessions.get(tmp_path, "planner")["provider"] == "codex_cli"


# ---------------------------------------------------------------- driver y probe
def test_driver_lists_models_from_codex_debug_models_and_checks_login(monkeypatch, fake):
    monkeypatch.setattr(providers.shutil, "which", lambda cmd: "codex" if cmd == "codex" else None)

    def ok_cli(_exe: str, args: list[str]) -> tuple[int, str, str]:
        if args == ["login", "status"]:
            return 0, "Logged in using ChatGPT\n", ""
        if args == ["debug", "models"]:
            return 0, SAMPLE_DEBUG_MODELS, ""
        raise AssertionError(args)

    monkeypatch.setattr(codex_driver, "run_cli", ok_cli)
    providers.clear_cache("codex_cli")

    conn = providers.test_connection("codex_cli")
    assert conn["ok"] is True and conn["models"] == 2  # `hide` se excluye
    listed = providers.list_models("codex_cli", refresh=True)
    assert [m["id"] for m in listed] == ["gpt-6.2-sol", "gpt-plain-cli"]
    sol_caps = providers.model_caps("codex_cli", "gpt-6.2-sol")
    assert sol_caps["effort"].supported is True
    assert sol_caps["effort"].choices == ("low", "medium", "high", "xhigh", "max")  # sin `ultra`
    assert sol_caps["effort"].default == "low"
    plain_caps = providers.model_caps("codex_cli", "gpt-plain-cli")
    assert plain_caps["effort"].supported is False

    llm = build_llm("codex_cli", "gpt-6.2-sol", {"effort": "medium"})
    assert isinstance(llm, CodexCliLlm) and llm.effort == "medium"
    assert providers.effective_temperature("codex_cli", 0.2, True) is None

    # Probe extremo a extremo
    fake(
        [
            _started(),
            _msg({"kind": "tool_call", "text": None, "tool": "ping", "args": {}, "calls": None}),
            _done(),
        ],
        [
            _started(),
            _msg({"kind": "text", "text": "OK", "tool": None, "args": None, "calls": None}),
            _done(),
        ],
    )
    out = probe.probe(
        "codex_cli", "gpt-6.2-sol", llm=CodexCliLlm(model="gpt-6.2-sol"), temperature=None
    )
    assert out["status"] == "OK"

    # Sesion no iniciada -> INVALID_KEY
    monkeypatch.setattr(
        codex_driver,
        "run_cli",
        lambda _e, a: (1, "", "Not logged in") if a == ["login", "status"] else (0, "", ""),
    )
    providers.clear_cache("codex_cli")
    bad = providers.test_connection("codex_cli")
    assert bad["ok"] is False and bad["kind"] == "INVALID_KEY"
