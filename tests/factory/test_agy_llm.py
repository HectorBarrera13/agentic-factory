"""Proveedor `agy_cli`: Antigravity CLI (`agy`) como LLM "tonto" de ADK.

Sin CLI real: `agy_llm.spawn` y `agy_cli.run_models` se reemplazan por falsos que registran
argv/stdin/cwd/env y devuelven eventos stream-json como los de `agy`. FACTORY_HOME apunta a un
temporal (conftest).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from google.adk.models.llm_request import LlmRequest
from google.genai import types

from factory_app import agy_llm, cli_llm, cli_sessions, probe, providers
from factory_app.agy_llm import AgyCliLlm
from factory_app.cli_llm import ClaudeCliLlm, CliLlmError, content_text
from factory_app.drivers import agy_cli as agy_driver
from factory_app.models import build_llm
from factory_app.orchestrator import _is_transient, _retry_hint_seconds

REPO = Path(__file__).resolve().parents[2]
SAMPLE_MODELS_OUT = """\
Fetching available models...
gemini-4-neon-high\tGemini 4 Neon (High)
gemini-4-neon-medium\tGemini 4 Neon (Medium)
gemini-4-neon-low\tGemini 4 Neon (Low)
gemini-pro-orchestrator-neon\tOrchestrator (Neon)
gemini-3.8-flash-low\tGemini 3.8 Flash (Low)
gemini-3.8-flash-medium\tGemini 3.8 Flash (Medium)
claude-sonnet-5-5-medium\tClaude Sonnet 5.5 (Medium)
"""


def _init(conv_id="conv-1", tools=("view_file", "run_command")):
    return {
        "event": "init",
        "conversation_id": conv_id,
        "init": {
            "cwd": "/tmp/cwd",
            "tools": list(tools),
            "permission_mode": "strict",
        },
    }


def _result(structured=None, response=None, status="SUCCESS", conv_id="conv-1", **extra):
    payload = {
        "conversation_id": conv_id,
        "status": status,
        "response": response or "",
        "duration_seconds": 1.2,
        "num_turns": 1,
        "usage": {
            "input_tokens": 100,
            "output_tokens": 25,
            "cache_read_tokens": 80,
            "total_tokens": 125,
        },
    }
    if structured is not None:
        payload["structured_output"] = structured
        if response is None:
            payload["response"] = json.dumps(structured)
    payload.update(extra)
    return {"event": "result", "result": payload}


class FakeAgyCli:
    """Respuestas en cola (una por turno) y registro de cada llamada."""

    def __init__(self, *turns: list[dict], code: int = 0, stderr: str = ""):
        self.turns = list(turns)
        self.calls: list[dict] = []
        self.code, self.stderr = code, stderr

    async def __call__(self, args, stdin, cwd, env, timeout):
        settings_file = args[args.index("--settings") + 1]
        schema_data = None
        if "--json-schema" in args:
            schema_file = args[args.index("--json-schema") + 1]
            schema_data = json.loads(Path(schema_file).read_text(encoding="utf-8"))
        stdin_event = json.loads(stdin.strip())
        self.calls.append({
            "args": args,
            "stdin": stdin,
            "prompt": stdin_event["message"]["content"],
            "stdin_event": stdin_event,
            "cwd": cwd,
            "env": env,
            "timeout": timeout,
            "settings": json.loads(Path(settings_file).read_text(encoding="utf-8")),
            "schema": schema_data,
        })
        events = self.turns.pop(0) if self.turns else []
        return self.code, "\n".join(json.dumps(e) for e in events), self.stderr


@pytest.fixture()
def fake(monkeypatch):
    monkeypatch.setattr(agy_llm, "find_executable", lambda: "agy")

    def install(*turns, **kw):
        cli = FakeAgyCli(*turns, **kw)
        monkeypatch.setattr(agy_llm, "spawn", cli)
        return cli

    return install


def _request(with_tool: bool = True) -> LlmRequest:
    decl = types.FunctionDeclaration(
        name="read_file",
        description="Lee un archivo del repo.",
        parameters_json_schema={
            "type": "object",
            "properties": {"relative_path": {"type": "string"}},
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
    req = LlmRequest(model="gemini-3.8-flash-low", contents=contents, config=config)
    if with_tool:
        req.tools_dict["read_file"] = object()
    return req


def _run(req: LlmRequest, model: str = "gemini-3.8-flash-low", effort: str | None = None):
    async def go():
        return [
            r
            async for r in AgyCliLlm(model=model, effort=effort).generate_content_async(req)
        ]

    responses = asyncio.run(go())
    assert len(responses) == 1
    return responses[0]


# ---------------------------------------------------------------- invocacion
def test_cli_runs_with_strict_settings_outside_the_repo(fake, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-test-not-real")  # pragma: allowlist secret
    monkeypatch.setenv("GOOGLE_API_KEY", "AIza-test-google")  # pragma: allowlist secret
    cli = fake([_init(), _result({"kind": "text", "text": "listo"})])
    _run(_request(), model="gemini-4-neon", effort="high")
    call = cli.calls[0]
    args = call["args"]
    assert args[0] == "agy"
    assert args[args.index("--input-format") + 1] == "stream-json"
    assert args[args.index("--output-format") + 1] == "stream-json"
    assert args[args.index("--model") + 1] == "gemini-4-neon"
    assert args[args.index("--effort") + 1] == "high"
    assert "--disable-slash-commands" in args
    assert "--json-schema" in args
    assert call["settings"]["toolPermission"] == "strict"
    assert call["settings"]["allowNonWorkspaceAccess"] is False
    assert call["settings"]["modelProvider"] == ""
    assert "command(*)" in call["settings"]["permissions"]["deny"]
    assert "write_file(*)" in call["settings"]["permissions"]["deny"]
    # carpeta temporal vacia, nunca el repo
    assert Path(call["cwd"]).resolve() != REPO and REPO not in Path(call["cwd"]).resolve().parents
    # usa la sesion de Antigravity, no las API keys
    assert "GEMINI_API_KEY" not in call["env"] and "GOOGLE_API_KEY" not in call["env"]


def test_suffixed_model_with_effort_strips_suffix_to_avoid_conflict(fake):
    cli = fake(
        [_init(), _result({"kind": "text", "text": "ok"})],
        [_init(), _result({"kind": "text", "text": "ok"})],
    )
    _run(_request(), model="gemini-4-hydrogen-low", effort="high")
    args_with_effort = cli.calls[0]["args"]
    assert args_with_effort[args_with_effort.index("--model") + 1] == "gemini-4-hydrogen"
    assert args_with_effort[args_with_effort.index("--effort") + 1] == "high"

    # sin --effort, el slug exacto se conserva intacto
    _run(_request(), model="gemini-4-hydrogen-low", effort=None)
    args_without_effort = cli.calls[1]["args"]
    assert args_without_effort[args_without_effort.index("--model") + 1] == "gemini-4-hydrogen-low"
    assert "--effort" not in args_without_effort


def test_prompt_and_transcript_carry_system_tools_and_history_in_ndjson(fake):
    cli = fake([_init(), _result({"kind": "text", "text": "ok"})])
    _run(_request())
    call = cli.calls[0]
    assert call["stdin_event"]["event"] == "user"
    prompt = call["prompt"]
    assert "[instrucciones_del_sistema]" in prompt
    assert "Eres el agente de prueba." in prompt
    assert "### read_file" in prompt and '"relative_path"' in prompt
    assert "Protocolo de respuesta" in prompt
    assert "[user]\nRevisa docs/SPEC.md" in prompt
    assert '[tool_call read_file]\n{"relative_path": "docs/SPEC.md"}' in prompt
    assert '[tool_result read_file]\n{"content": "hola"}' in prompt
    assert call["schema"]["properties"]["tool"]["enum"] == ["read_file"]


def test_without_tools_there_is_no_schema_and_text_is_free(fake):
    cli = fake([_init(), _result(response="respuesta libre")])
    resp = _run(_request(with_tool=False))
    assert "--json-schema" not in cli.calls[0]["args"]
    assert "Protocolo" not in cli.calls[0]["prompt"]
    assert resp.content.parts[0].text == "respuesta libre"


# ---------------------------------------------------------------- respuesta
def test_tool_call_becomes_an_adk_function_call(fake):
    fake([
        _init(),
        _result(
            {"kind": "tool_call", "tool": "read_file", "args": {"relative_path": "a.py"},
             "text": "voy a leer"},
            response='{"kind":"tool_call"}\n{"kind":"tool_call","tool":"read_file"}',
        ),
    ])
    resp = _run(_request())
    text, call = resp.content.parts
    assert text.text == "voy a leer"
    fc = call.function_call
    assert (
        fc.name == "read_file"
        and fc.args == {"relative_path": "a.py"}
        and fc.id.startswith("agy-")
    )
    assert resp.usage_metadata.prompt_token_count == 100
    assert resp.usage_metadata.candidates_token_count == 25
    assert resp.usage_metadata.cached_content_token_count == 80
    assert resp.usage_metadata.total_token_count == 125


def test_final_text(fake):
    fake([_init(), _result({"kind": "text", "text": "RECOMMENDATION: PROCEED"})])
    resp = _run(_request())
    assert resp.content.role == "model"
    assert resp.content.parts[0].text == "RECOMMENDATION: PROCEED"


@pytest.mark.parametrize(
    ("events", "message"),
    [
        (
            [_init(), _result({"kind": "tool_call", "tool": "rm_rf", "args": {}})],
            "herramienta desconocida",
        ),
        (
            [
                _init(),
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 1,
                        "state": "DONE",
                        "step_type": "tool",
                        "tool_name": "run_command",
                        "tool_info": {"name": "run_command", "output": "ok"},
                    },
                },
                _result({"kind": "text", "text": "x"}),
            ],
            "ejecuto la herramienta 'run_command'",
        ),
        (
            [
                _init(),
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 1,
                        "state": "DONE",
                        "step_type": "subagent",
                        "subagent_info": {"subagents": [{"type_name": "research"}]},
                    },
                },
                _result({"kind": "text", "text": "x"}),
            ],
            "subagente",
        ),
        (
            [_init(), _result(status="ERROR", error="permission denied")],
            "agy CLI: ERROR permission denied",
        ),
        ([_init()], "no devolvio un evento result"),
    ],
)
def test_responses_outside_model_mode_are_rejected(fake, events, message):
    fake(events)
    with pytest.raises(CliLlmError, match=message):
        _run(_request())


def test_a_denied_native_tool_attempt_is_tolerated(fake):
    """Si el modelo intenta una tool nativa y el modo estricto la rechaza con error antes
    de responder por structured_output, nada se ejecuto: se acepta."""
    fake([
        _init(),
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "view_file",
                "tool_info": {
                    "name": "view_file",
                    "error": {"type": "PERMISSION_DENIED", "message": "denied by strict"},
                },
            },
        },
        _result({"kind": "tool_call", "tool": "read_file", "args": {"relative_path": "a"}}),
    ])
    assert _run(_request()).content.parts[0].function_call.name == "read_file"


def test_cli_crash_and_error_classification(fake):
    fake([], code=1, stderr="authentication required: run agy to sign in")
    with pytest.raises(CliLlmError, match="salio con 1: authentication required"):
        _run(_request())
    auth_err = CliLlmError("agy CLI salio con 1: authentication required")
    assert probe.classify(auth_err) == "INVALID_KEY"

    quota_err = CliLlmError("agy CLI: ERROR resource_exhausted retryDelay: 720s")
    assert _is_transient(quota_err) and probe.classify(quota_err) == "QUOTA"
    assert _retry_hint_seconds(quota_err) == 720


def test_missing_executable(monkeypatch):
    monkeypatch.setattr(agy_llm, "find_executable", lambda: None)
    with pytest.raises(CliLlmError, match="no se encontro el ejecutable"):
        _run(_request())


# ---------------------------------------------------------------- integracion
def test_probe_runs_end_to_end_through_adk(fake):
    fake(
        [_init(), _result({"kind": "tool_call", "tool": "ping", "args": {}})],
        [_init(), _result({"kind": "text", "text": "OK"})],
    )
    out = probe.probe(
        "agy_cli",
        "gemini-3.8-flash-low",
        llm=AgyCliLlm(model="gemini-3.8-flash-low"),
        temperature=None,
    )
    assert out["status"] == "OK", out


def test_provider_registration_and_models_listing(monkeypatch):
    llm = build_llm("agy_cli", "gemini-4-neon-medium", {"effort": "high"})
    assert isinstance(llm, AgyCliLlm) and llm.model == "gemini-4-neon-medium"
    assert llm.effort == "high"
    assert providers.effective_temperature("agy_cli", 0.2, True) is None
    info = providers.info("agy_cli")
    assert info.cli and info.variant_of == "gemini"
    assert not info.needs_key and not info.needs_url

    monkeypatch.setattr(providers.shutil, "which", lambda _name: "agy")
    monkeypatch.setattr(agy_driver.shutil, "which", lambda _name: "agy")
    monkeypatch.setattr(agy_driver, "run_models", lambda _exe: (0, SAMPLE_MODELS_OUT, ""))
    providers.clear_cache("agy_cli")
    listed = providers.list_models("agy_cli", refresh=True)
    by_id = {m["id"]: m["label"] for m in listed}
    # familias con multiples niveles se agrupan en un unico modelo base sin duplicar
    assert by_id["gemini-4-neon"] == "Gemini 4 Neon"
    assert by_id["gemini-3.8-flash"] == "Gemini 3.8 Flash"
    assert "gemini-4-neon-medium" not in by_id
    # variante unica y modelo sin sufijo conservan su slug exacto
    assert by_id["claude-sonnet-5-5-medium"] == "Claude Sonnet 5.5 (Medium)"
    assert by_id["gemini-pro-orchestrator-neon"] == "Orchestrator (Neon)"
    assert "Fetching available models..." not in by_id

    # capacidades inferidas por familia y persistidas para model_caps
    neon_caps = providers.model_caps("agy_cli", "gemini-4-neon")
    assert neon_caps["effort"].supported is True
    assert neon_caps["effort"].choices == ("low", "medium", "high")
    flash_caps = providers.model_caps("agy_cli", "gemini-3.8-flash")
    assert flash_caps["effort"].supported is True
    assert flash_caps["effort"].choices == ("low", "medium")
    single_caps = providers.model_caps("agy_cli", "claude-sonnet-5-5-medium")
    assert single_caps["effort"].supported is False
    orch_caps = providers.model_caps("agy_cli", "gemini-pro-orchestrator-neon")
    assert orch_caps["effort"].supported is False

    # error de autenticacion en `agy models`
    monkeypatch.setattr(agy_driver, "run_models", lambda _exe: (1, "", "authentication required"))
    out_auth = providers.test_connection("agy_cli")
    assert out_auth["ok"] is False and out_auth["kind"] == "INVALID_KEY"

    # ejecutable ausente
    monkeypatch.setattr(agy_driver.shutil, "which", lambda _name: None)
    out_missing = providers.test_connection("agy_cli")
    assert out_missing["ok"] is False and out_missing["kind"] == "NO_CLI"


# ---------------------------------------------------------------- sesion por (CR, rol)
def _ok(text="ok", conv_id="conv-1"):
    return [_init(conv_id=conv_id), _result({"kind": "text", "text": text}, conv_id=conv_id)]


def _conv_arg(call):
    args = call["args"]
    return args[args.index("--conversation") + 1] if "--conversation" in args else None


def _bound_run(req, run_dir, role="coder", model="gemini-3.8-flash-low"):
    async def go():
        with cli_sessions.bound(run_dir, role):
            return [r async for r in AgyCliLlm(model=model).generate_content_async(req)]

    return asyncio.run(go())[0]


def _phase(first="Fase implement de CR-001", turns=0):
    contents = [types.Content(role="user", parts=[types.Part(text=first)])]
    for i in range(turns):
        contents += [
            types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            name="read_file", args={"relative_path": f"f{i}.py"}
                        )
                    )
                ],
            ),
            types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            name="read_file", response={"content": f"contenido {i}"}
                        )
                    )
                ],
            ),
        ]
    return contents


def _req(contents):
    req = _request()
    req.contents = contents
    return req


def test_first_call_creates_role_session_from_returned_conversation_id(fake, tmp_path):
    cli = fake([
        _init(conv_id="conv-coder-1"),
        _result(
            {"kind": "tool_call", "tool": "read_file", "args": {"relative_path": "f0.py"}},
            conv_id="conv-coder-1",
        ),
    ])
    _bound_run(_req(_phase()), tmp_path)
    assert _conv_arg(cli.calls[0]) is None
    assert "[instrucciones_del_sistema]" in cli.calls[0]["prompt"]
    record = cli_sessions.get(tmp_path, "coder")
    assert record["session_id"] == "conv-coder-1"
    assert record["provider"] == "agy_cli"
    assert record["model"] == "gemini-3.8-flash-low"
    assert record["calls"] == 1
    assert record["sent"] == 2
    assert Path(cli.calls[0]["cwd"]).resolve() != REPO


def test_next_turn_resumes_and_sends_only_delta_without_resending_system(fake, tmp_path):
    cli = fake(
        [
            _init(conv_id="conv-1"),
            _result(
                {"kind": "tool_call", "tool": "read_file", "args": {"relative_path": "f0.py"}},
                conv_id="conv-1",
            ),
        ],
        _ok(conv_id="conv-1"),
    )
    _bound_run(_req(_phase()), tmp_path)
    _bound_run(_req(_phase(turns=1)), tmp_path)
    assert _conv_arg(cli.calls[1]) == "conv-1"
    prompt = cli.calls[1]["prompt"]
    assert prompt.startswith("[tool_result read_file]") and "contenido 0" in prompt
    assert "Fase implement" not in prompt
    assert "[instrucciones_del_sistema]" not in prompt
    assert cli_sessions.get(tmp_path, "coder")["calls"] == 2


def test_new_phase_continues_conversation_with_new_phase_and_system(fake, tmp_path):
    cli = fake(_ok(conv_id="conv-1"), _ok(conv_id="conv-1"))
    _bound_run(_req(_phase("Fase implement de CR-001")), tmp_path)
    _bound_run(_req(_phase("Fase fix de CR-001")), tmp_path)
    assert _conv_arg(cli.calls[1]) == "conv-1"
    prompt = cli.calls[1]["prompt"]
    assert "[instrucciones_del_sistema]" in prompt
    assert "[sistema]\nEmpieza una fase nueva" in prompt and "Fase fix" in prompt


def test_switching_cli_provider_for_same_role_starts_fresh_session(fake, monkeypatch, tmp_path):
    monkeypatch.setattr(cli_llm, "find_executable", lambda: "claude")

    class FakeClaude:
        def __init__(self):
            self.calls = []

        async def __call__(self, args, stdin, cwd, env, timeout):
            self.calls.append(args)
            events = [
                {
                    "type": "system",
                    "subtype": "init",
                    "tools": ["StructuredOutput"],
                    "mcp_servers": [],
                },
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "structured_output": {"kind": "text", "text": "claude-ok"},
                },
            ]
            return 0, "\n".join(json.dumps(e) for e in events), ""

    claude_fake = FakeClaude()
    monkeypatch.setattr(cli_llm, "spawn", claude_fake)
    agy_fake = fake(_ok(conv_id="agy-conv-1"))

    async def run_claude():
        with cli_sessions.bound(tmp_path, "coder"):
            llm = ClaudeCliLlm(model="haiku")
            return [r async for r in llm.generate_content_async(_req(_phase()))]

    asyncio.run(run_claude())
    assert cli_sessions.get(tmp_path, "coder")["provider"] == "claude_cli"

    # Al cambiar a agy_cli para el mismo rol, no reusa la sesion de claude_cli
    _bound_run(_req(_phase()), tmp_path, role="coder")
    assert _conv_arg(agy_fake.calls[0]) is None
    assert cli_sessions.get(tmp_path, "coder")["provider"] == "agy_cli"
    assert cli_sessions.get(tmp_path, "coder")["session_id"] == "agy-conv-1"


def test_lost_session_is_replaced_with_a_new_conversation(fake, tmp_path):
    cli = fake(_ok(conv_id="conv-old"), [], _ok(text="de nuevo", conv_id="conv-new"))
    _bound_run(_req(_phase()), tmp_path)
    resp = _bound_run(_req(_phase(turns=1)), tmp_path)
    assert _conv_arg(cli.calls[1]) == "conv-old"
    assert _conv_arg(cli.calls[2]) is None
    assert "Fase implement" in cli.calls[2]["prompt"]
    assert resp.content.parts[0].text == "de nuevo"
    assert cli_sessions.get(tmp_path, "coder")["session_id"] == "conv-new"


@pytest.mark.parametrize(
    "error_text",
    ["resource_exhausted", "HTTP 429 overloaded", "authentication required"],
)
def test_quota_and_auth_errors_do_not_burn_the_session(fake, tmp_path, error_text):
    cli = fake(
        _ok(conv_id="conv-keep"),
        [
            _init(conv_id="conv-keep"),
            _result(status="ERROR", error=error_text, conv_id="conv-keep"),
        ],
    )
    _bound_run(_req(_phase()), tmp_path)
    with pytest.raises(CliLlmError):
        _bound_run(_req(_phase(turns=1)), tmp_path)
    assert len(cli.calls) == 2
    assert cli_sessions.get(tmp_path, "coder")["session_id"] == "conv-keep"


def test_without_binding_nothing_is_persisted(fake, tmp_path):
    cli = fake(_ok())
    _run(_request())
    assert _conv_arg(cli.calls[0]) is None
    assert not (tmp_path / cli_sessions.FILE).exists()


def test_fingerprint_ignores_agy_and_adk_call_ids():
    a = types.Content(
        role="model",
        parts=[
            types.Part(
                function_call=types.FunctionCall(
                    id="adk-1", name="read_file", args={"relative_path": "a"}
                )
            )
        ],
    )
    b = types.Content(
        role="model",
        parts=[
            types.Part(
                function_call=types.FunctionCall(
                    id="agy-2", name="read_file", args={"relative_path": "a"}
                )
            )
        ],
    )
    assert content_text(a) == content_text(b)


def test_crash_after_init_surfaces_stderr_instead_of_missing_result(fake):
    fake([_init()], code=1, stderr="fatal: connection reset by peer")
    with pytest.raises(CliLlmError, match="salio con 1: fatal: connection reset"):
        _run(_request())


def test_single_variant_model_falls_back_without_effort_on_invalid_selection(fake):
    cli = fake(
        [_result(status="ERROR", error='invalid model selection (--model "gpt-oss-120b")')],
        [_init(), _result({"kind": "text", "text": "ok"})],
    )
    resp = _run(_request(), model="gpt-oss-120b-medium", effort="high")
    assert resp.content.parts[0].text == "ok"
    first, second = cli.calls[0]["args"], cli.calls[1]["args"]
    assert first[first.index("--model") + 1] == "gpt-oss-120b"
    assert first[first.index("--effort") + 1] == "high"
    assert second[second.index("--model") + 1] == "gpt-oss-120b-medium"
    assert "--effort" not in second


def test_migrating_from_suffixed_slug_to_base_slug_keeps_session(fake, tmp_path):
    cli = fake(_ok(conv_id="conv-1"), _ok(conv_id="conv-1"), _ok(conv_id="conv-2"))
    _bound_run(_req(_phase()), tmp_path, model="gemini-4-hydrogen-low")
    _bound_run(_req(_phase(turns=1)), tmp_path, model="gemini-4-hydrogen")
    assert _conv_arg(cli.calls[1]) == "conv-1"
    # otro modelo distinto si inicia conversacion nueva
    _bound_run(_req(_phase()), tmp_path, model="gemini-4-neon")
    assert _conv_arg(cli.calls[2]) is None
    assert cli_sessions.get(tmp_path, "coder")["session_id"] == "conv-2"


def test_unbound_run_cleans_up_ephemeral_conversation_while_bound_keeps_it(
    fake, monkeypatch, tmp_path
):
    cleaned: list[tuple[str, str]] = []

    async def fake_cleanup(exe: str, conv_id: str) -> None:
        cleaned.append((exe, conv_id))

    monkeypatch.setattr(agy_llm, "cleanup", fake_cleanup)
    fake(_ok(conv_id="conv-probe"), _ok(conv_id="conv-run"))

    _run(_request())
    assert cleaned == [("agy", "conv-probe")]

    _bound_run(_req(_phase()), tmp_path)
    assert cleaned == [("agy", "conv-probe")]


def test_tool_calls_batch_becomes_multiple_adk_function_calls(fake):
    fake([
        _init(),
        _result({
            "kind": "tool_calls",
            "calls": [
                {"tool": "read_file", "args": {"relative_path": "a.js"}},
                {"tool": "read_file", "args": {"relative_path": "b.js"}},
            ],
        }),
    ])
    resp = _run(_request())
    assert len(resp.content.parts) == 2
    assert [p.function_call.args["relative_path"] for p in resp.content.parts] == ["a.js", "b.js"]


def test_persistent_session_reuses_one_process_and_closes_with_phase(monkeypatch, tmp_path):
    monkeypatch.setattr(agy_llm, "find_executable", lambda: "agy")
    monkeypatch.setattr(agy_llm, "spawn", None)

    created: list[object] = []

    class FakePersistent:
        def __init__(self, exe, model, effort, schema, conv_id, cwd, timeout, key=None):
            self.exe = exe
            self.model = model
            self.effort = effort
            self.schema = schema
            self.conversation_id = conv_id
            self.cwd = cwd
            self.timeout = timeout
            self.key = key
            self.alive = False
            self.turns: list[str] = []
            self.closed_async = 0
            self.closed_sync = 0
            created.append(self)

        async def start(self):
            self.alive = True

        async def send_turn(self, prompt_text, timeout):
            self.turns.append(prompt_text)
            n = len(self.turns)
            self.conversation_id = self.conversation_id or "conv-persist"
            return {
                "conversation_id": self.conversation_id,
                "status": "SUCCESS",
                "structured_output": (
                    {"kind": "tool_call", "tool": "read_file", "args": {"relative_path": "f0.py"}}
                    if n == 1
                    else {"kind": "text", "text": "listo"}
                ),
                "usage": {
                    "input_tokens": 100 * n,
                    "output_tokens": 20 * n,
                    "cache_read_tokens": 50 * n,
                    "total_tokens": 120 * n,
                },
            }

        async def aclose(self):
            self.alive = False
            self.closed_async += 1

        def close_sync(self):
            self.alive = False
            self.closed_sync += 1

    monkeypatch.setattr(agy_llm, "open_session", FakePersistent)

    async def run_phase():
        with cli_sessions.bound(tmp_path, "coder"):
            llm = AgyCliLlm(model="gemini-3.8-flash")
            try:
                r1 = [r async for r in llm.generate_content_async(_req(_phase()))][0]
                r2 = [r async for r in llm.generate_content_async(_req(_phase(turns=1)))][0]
            finally:
                await cli_sessions.aclose()
            return r1, r2

    r1, r2 = asyncio.run(run_phase())
    assert len(created) == 1
    sess = created[0]
    assert len(sess.turns) == 2
    assert "[instrucciones_del_sistema]" in sess.turns[0]
    assert sess.turns[1].startswith("[tool_result read_file]")
    assert sess.closed_async == 1 and not sess.alive
    assert r1.content.parts[0].function_call.name == "read_file"
    assert r2.content.parts[0].text == "listo"

    # Si no se llamo `aclose()`, el `finally:` de `bound()` limpia via `close_sync()`
    with cli_sessions.bound(tmp_path / "sync-check", "reviewer"):
        asyncio.run(
            AgyCliLlm(model="gemini-3.8-flash").generate_content_async(_req(_phase())).__anext__()
        )
    assert created[1].closed_sync == 1


def test_persistent_session_recovers_when_process_dies_mid_phase(monkeypatch, tmp_path):
    monkeypatch.setattr(agy_llm, "find_executable", lambda: "agy")
    monkeypatch.setattr(agy_llm, "spawn", None)

    created: list[object] = []

    class FakeFlaky:
        def __init__(self, exe, model, effort, schema, conv_id, cwd, timeout, key=None):
            self.conversation_id = conv_id
            self.key = key
            self.alive = False
            self.idx = len(created)
            created.append(self)

        async def start(self):
            self.alive = True

        async def send_turn(self, prompt_text, timeout):
            if self.idx == 1:
                self.alive = False
                raise CliLlmError("el CLI no devolvio un evento result")
            self.conversation_id = f"conv-{self.idx}"
            return {
                "conversation_id": self.conversation_id,
                "status": "SUCCESS",
                "structured_output": {"kind": "text", "text": f"ok-{self.idx}"},
                "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            }

        async def aclose(self):
            self.alive = False

        def close_sync(self):
            self.alive = False

    monkeypatch.setattr(agy_llm, "open_session", FakeFlaky)

    async def run_two():
        with cli_sessions.bound(tmp_path, "coder"):
            llm = AgyCliLlm(model="gemini-3.8-flash")
            try:
                await llm.generate_content_async(_req(_phase())).__anext__()
                created[0].alive = False  # simula caida entre turnos
                return await llm.generate_content_async(_req(_phase(turns=1))).__anext__()
            finally:
                await cli_sessions.aclose()

    resp = asyncio.run(run_two())
    assert len(created) == 3  # 0 ok, 1 falla reanudando, 2 abre sesion nueva
    assert resp.content.parts[0].text == "ok-2"
    assert cli_sessions.get(tmp_path, "coder")["session_id"] == "conv-2"


def test_persistent_session_computes_usage_deltas_and_enforces_guards(monkeypatch, tmp_path):
    from factory_app.agy_llm import _PersistentAgySession

    class FakeStdin:
        def __init__(self):
            self.chunks: list[bytes] = []
            self.closed = False

        def write(self, data: bytes):
            self.chunks.append(data)

        async def drain(self):
            pass

        def close(self):
            self.closed = True

    class FakeProc:
        def __init__(self, lines: list[dict]):
            self.stdin = FakeStdin()
            self.stdout = asyncio.StreamReader()
            for ev in lines:
                self.stdout.feed_data((json.dumps(ev) + "\n").encode("utf-8"))
            self.stderr = asyncio.StreamReader()
            self.stderr.feed_eof()
            self.returncode = None

        async def wait(self):
            self.returncode = 0
            return 0

        def kill(self):
            self.returncode = -9

    async def scenario():
        sess = _PersistentAgySession("agy", "gemini-3.8-flash", None, None, None, tmp_path)
        proc = FakeProc([
            _init(conv_id="c-stream"),
            _result(
                response="uno",
                conv_id="c-stream",
                usage={
                    "input_tokens": 100,
                    "output_tokens": 10,
                    "cache_read_tokens": 0,
                    "total_tokens": 110,
                },
            ),
            _result(
                response="dos",
                conv_id="c-stream",
                usage={
                    "input_tokens": 120,
                    "output_tokens": 25,
                    "cache_read_tokens": 90,
                    "total_tokens": 145,
                },
            ),
            {
                "event": "step_update",
                "step_update": {
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "run_command",
                    "tool_info": {"name": "run_command", "output": "pwned"},
                },
            },
        ])
        sess._proc = proc
        r1 = await sess.send_turn("hola", 10.0)
        r2 = await sess.send_turn("sigue", 10.0)
        assert r1["usage"] == {
            "input_tokens": 100, "output_tokens": 10, "cache_read_tokens": 0, "total_tokens": 110
        }
        assert r2["usage"] == {
            "input_tokens": 20, "output_tokens": 15, "cache_read_tokens": 90, "total_tokens": 35
        }
        with pytest.raises(CliLlmError, match="ejecuto la herramienta 'run_command'"):
            await sess.send_turn("peligro", 10.0)
        assert not sess.alive

    asyncio.run(scenario())
