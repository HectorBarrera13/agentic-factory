"""Proveedor `claude_cli`: Claude Code (`claude -p`) como LLM "tonto" de ADK.

Sin CLI real: `cli_llm.spawn` se reemplaza por un falso que registra argv/stdin/cwd/env y
devuelve eventos stream-json como los del CLI. FACTORY_HOME apunta a un temporal (conftest).
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest
from google.adk.models.llm_request import LlmRequest
from google.genai import types

from factory_app import cli_llm, cli_sessions, probe, providers
from factory_app.cli_llm import ClaudeCliLlm, CliLlmError, content_text
from factory_app.models import build_llm
from factory_app.orchestrator import _is_transient, _retry_hint_seconds

REPO = Path(__file__).resolve().parents[2]
RESTRICTIONS = ["--tools", "", "--strict-mcp-config", "--setting-sources", "",
                "--disable-slash-commands", "--no-session-persistence"]


def _init(tools=("StructuredOutput",), mcp=()):
    return {"type": "system", "subtype": "init", "tools": list(tools),
            "mcp_servers": list(mcp)}


def _result(structured=None, text=None, **extra):
    out = {"type": "result", "subtype": "success", "is_error": False, "num_turns": 2,
           "permission_denials": [], "usage": {"input_tokens": 10, "output_tokens": 5}}
    if structured is not None:
        out["structured_output"] = structured
        out["result"] = json.dumps(structured)
    if text is not None:
        out["result"] = text
    out.update(extra)
    return out


class FakeCli:
    """Respuestas en cola (una por turno) y registro de cada llamada."""

    def __init__(self, *turns: list[dict], code: int = 0, stderr: str = ""):
        self.turns = list(turns)
        self.calls: list[dict] = []
        self.code, self.stderr = code, stderr

    async def __call__(self, args, stdin, cwd, env, timeout):
        system_file = args[args.index("--system-prompt-file") + 1]
        self.calls.append({"args": args, "stdin": stdin, "cwd": cwd, "env": env,
                           "timeout": timeout,
                           "system": Path(system_file).read_text(encoding="utf-8")})
        events = self.turns.pop(0) if self.turns else []
        return self.code, "\n".join(json.dumps(e) for e in events), self.stderr


@pytest.fixture()
def fake(monkeypatch):
    monkeypatch.setattr(cli_llm, "find_executable", lambda: "claude")

    def install(*turns, **kw):
        cli = FakeCli(*turns, **kw)
        monkeypatch.setattr(cli_llm, "spawn", cli)
        return cli

    return install


def read_file(relative_path: str) -> dict:
    """Lee un archivo del repo.

    Args:
        relative_path: ruta relativa.
    """
    return {"ok": True}


def _request(with_tool: bool = True) -> LlmRequest:
    decl = types.FunctionDeclaration(
        name="read_file", description="Lee un archivo del repo.",
        parameters_json_schema={"type": "object",
                                "properties": {"relative_path": {"type": "string"}},
                                "required": ["relative_path"]})
    config = types.GenerateContentConfig(
        system_instruction="Eres el agente de prueba.",
        tools=[types.Tool(function_declarations=[decl])] if with_tool else None)
    contents = [
        types.Content(role="user", parts=[types.Part(text="Revisa docs/SPEC.md")]),
        types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(
            name="read_file", args={"relative_path": "docs/SPEC.md"}))]),
        types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
            name="read_file", response={"content": "hola"}))]),
    ]
    req = LlmRequest(model="haiku", contents=contents, config=config)
    if with_tool:
        req.tools_dict["read_file"] = object()  # solo importa el nombre
    return req


def _run(req: LlmRequest, model: str = "haiku"):
    async def go():
        return [r async for r in ClaudeCliLlm(model=model).generate_content_async(req)]

    responses = asyncio.run(go())
    assert len(responses) == 1
    return responses[0]


# ---------------------------------------------------------------- invocacion
def test_cli_runs_without_its_own_harness_outside_the_repo(fake, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-not-real")  # pragma: allowlist secret
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok-test")  # pragma: allowlist secret
    cli = fake([_init(), _result({"kind": "text", "text": "listo"})])
    _run(_request(), model="sonnet")
    call = cli.calls[0]
    args = call["args"]
    assert args[:2] == ["claude", "-p"] and args[args.index("--model") + 1] == "sonnet"
    joined = "\x00".join(args)
    assert "\x00".join(RESTRICTIONS) in joined
    assert "--json-schema" in args and "--bare" not in args
    assert args[args.index("--output-format") + 1] == "stream-json"
    # carpeta temporal vacia, nunca el repo (CLAUDE.md / memoria)
    assert Path(call["cwd"]).resolve() != REPO and REPO not in Path(call["cwd"]).resolve().parents
    # la suscripcion, no la API key
    assert "ANTHROPIC_API_KEY" not in call["env"] and "ANTHROPIC_AUTH_TOKEN" not in call["env"]


def test_system_prompt_and_transcript_carry_tools_and_history(fake):
    cli = fake([_init(), _result({"kind": "text", "text": "ok"})])
    _run(_request())
    call = cli.calls[0]
    assert call["system"].startswith("Eres el agente de prueba.")
    assert "### read_file" in call["system"] and '"relative_path"' in call["system"]
    assert "Protocolo de respuesta" in call["system"]
    stdin = call["stdin"]
    assert "[user]\nRevisa docs/SPEC.md" in stdin
    assert '[tool_call read_file]\n{"relative_path": "docs/SPEC.md"}' in stdin
    assert '[tool_result read_file]\n{"content": "hola"}' in stdin
    schema = json.loads(call["args"][call["args"].index("--json-schema") + 1])
    assert schema["properties"]["tool"]["enum"] == ["read_file"]


def test_without_tools_there_is_no_schema_and_text_is_free(fake):
    cli = fake([_init(tools=()), _result(text="respuesta libre")])
    resp = _run(_request(with_tool=False))
    assert "--json-schema" not in cli.calls[0]["args"]
    assert "Protocolo" not in cli.calls[0]["system"]
    assert resp.content.parts[0].text == "respuesta libre"


# ---------------------------------------------------------------- respuesta
def test_tool_call_becomes_an_adk_function_call(fake):
    fake([_init(), _result({"kind": "tool_call", "tool": "read_file",
                            "args": {"relative_path": "a.py"}, "text": "voy a leer"})])
    resp = _run(_request())
    text, call = resp.content.parts
    assert text.text == "voy a leer"
    fc = call.function_call
    assert fc.name == "read_file" and fc.args == {"relative_path": "a.py"} and fc.id
    assert resp.usage_metadata.prompt_token_count == 10
    assert resp.usage_metadata.candidates_token_count == 5


def test_tool_calls_batch_becomes_multiple_adk_function_calls(fake):
    fake([_init(), _result({
        "kind": "tool_calls",
        "text": "leo dos",
        "calls": [
            {"tool": "read_file", "args": {"relative_path": "a.py"}},
            {"tool": "read_file", "args": {"relative_path": "b.py"}},
        ],
    })])
    resp = _run(_request())
    text, first, second = resp.content.parts
    assert text.text == "leo dos"
    assert first.function_call.name == "read_file"
    assert first.function_call.args == {"relative_path": "a.py"}
    assert second.function_call.args == {"relative_path": "b.py"}
    assert first.function_call.id != second.function_call.id


@pytest.mark.parametrize(
    ("structured", "message"),
    [
        ({"kind": "tool_calls", "calls": []}, "sin lista de llamadas"),
        (
            {"kind": "tool_calls", "calls": [{"tool": "rm_rf", "args": {}}]},
            "herramienta desconocida",
        ),
    ],
)
def test_invalid_tool_calls_batch_is_rejected(fake, structured, message):
    fake([_init(), _result(structured)])
    with pytest.raises(CliLlmError, match=message):
        _run(_request())


def test_final_text(fake):
    fake([_init(), _result({"kind": "text", "text": "RECOMMENDATION: PROCEED"})])
    resp = _run(_request())
    assert resp.content.role == "model"
    assert resp.content.parts[0].text == "RECOMMENDATION: PROCEED"


@pytest.mark.parametrize(
    ("events", "message"),
    [
        ([_init(), _result({"kind": "tool_call", "tool": "rm_rf", "args": {}})],
         "herramienta desconocida"),
        ([_init(tools=("StructuredOutput", "Bash")), _result({"kind": "text", "text": "x"})],
         "herramientas propias"),
        ([_init(mcp=({"name": "x"},)), _result({"kind": "text", "text": "x"})], "MCP"),
        ([_init(), {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "dir"}}]}},
          {"type": "user", "message": {"content": [
              {"type": "tool_result", "tool_use_id": "t1", "content": "a.txt"}]}},
          _result({"kind": "text", "text": "x"})], "ejecuto la herramienta 'Bash'"),
        ([_init(), _result({"kind": "text", "text": "x"},
                           permission_denials=[{"tool_name": "Write"}])], "permisos"),
        ([_init()], "no devolvio un evento result"),
    ],
)
def test_responses_outside_model_mode_are_rejected(fake, events, message):
    fake(events)
    with pytest.raises(CliLlmError, match=message):
        _run(_request())


def test_a_direct_call_the_cli_refused_is_tolerated(fake):
    """El modelo a veces intenta llamar directo una tool de la lista: el CLI no la tiene y
    devuelve error; despues responde por el JSON. Nada se ejecuto: se acepta."""
    fake([_init(),
          {"type": "assistant", "message": {"content": [
              {"type": "tool_use", "id": "t1", "name": "read_file", "input": {}}]}},
          {"type": "user", "message": {"content": [
              {"type": "tool_result", "tool_use_id": "t1", "is_error": True,
               "content": "No such tool available: read_file"}]}},
          _result({"kind": "tool_call", "tool": "read_file", "args": {"relative_path": "a"}})])
    assert _run(_request()).content.parts[0].function_call.name == "read_file"


def test_cli_crash_reports_exit_code_and_stderr(fake):
    fake([], code=1, stderr="Invalid API key · Please run /login")
    with pytest.raises(CliLlmError, match="salio con 1: Invalid API key"):
        _run(_request())
    assert probe.classify(CliLlmError("claude CLI salio con 1: Invalid API key")) == "INVALID_KEY"


def test_crash_after_init_keeps_stderr(fake):
    """Emite `init` y muere sin `result`: el motivo real (stderr) no se pierde."""
    fake([_init()], code=1, stderr="Invalid API key · Please run /login")
    with pytest.raises(CliLlmError, match="salio con 1: Invalid API key") as info:
        _run(_request())
    assert probe.classify(info.value) == "INVALID_KEY"


def test_subscription_limit_maps_to_quota_with_retry_hint(fake):
    resets = time.time() + 3 * 3600
    fake([_init(), {"type": "rate_limit_event", "rate_limit_info": {
        "status": "rejected", "resetsAt": resets, "rateLimitType": "five_hour"}},
          _result(text="You've hit your limit", is_error=True)])
    with pytest.raises(CliLlmError) as info:
        _run(_request())
    exc = info.value
    assert _is_transient(exc) and probe.classify(exc) == "QUOTA"
    hint = _retry_hint_seconds(exc)
    assert hint is not None and hint > 600  # el orquestador lo trata como cuota larga


def test_an_allowed_rate_limit_event_is_not_an_error(fake):
    fake([_init(), {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}},
          _result({"kind": "text", "text": "ok"})])
    assert _run(_request()).content.parts[0].text == "ok"


def test_missing_executable(monkeypatch):
    monkeypatch.setattr(cli_llm, "find_executable", lambda: None)
    with pytest.raises(CliLlmError, match="no se encontro el ejecutable"):
        _run(_request())


# ---------------------------------------------------------------- integracion
def test_probe_runs_end_to_end_through_adk(fake):
    fake([_init(), _result({"kind": "tool_call", "tool": "ping", "args": {}})],
         [_init(), _result({"kind": "text", "text": "OK"})])
    out = probe.probe("claude_cli", "haiku", llm=ClaudeCliLlm(model="haiku"), temperature=None)
    assert out["status"] == "OK", out


def test_provider_registration(monkeypatch):
    llm = build_llm("claude_cli", "sonnet")
    assert isinstance(llm, ClaudeCliLlm) and llm.model == "sonnet"
    assert providers.effective_temperature("claude_cli", 0.2, True) is None
    info = providers.info("claude_cli")
    assert info.cli and not info.needs_key and not info.needs_url

    monkeypatch.setattr(providers.shutil, "which", lambda _name: "claude")
    providers.clear_cache("claude_cli")
    listed = providers.list_models("claude_cli", refresh=True)
    # sin listado propio: los modelos de Claude del catalogo con su nombre, y al final los
    # alias (no se sabe a que version apunta cada uno)
    named = {m["id"]: m["label"] for m in listed if not m.get("alias")}
    assert named["claude-sonnet-5-5"] == "Claude Sonnet 5.5"
    assert [m["id"] for m in listed[-4:]] == ["fable", "haiku", "opus", "sonnet"]
    monkeypatch.setattr(providers.shutil, "which", lambda _name: None)
    out = providers.test_connection("claude_cli")
    assert out["ok"] is False and out["kind"] == "NO_CLI"


# ---------------------------------------------------------------- sesion por (CR, rol)
def _ok(text="ok"):
    return [_init(), _result({"kind": "text", "text": text})]


def _session_args(call):
    args = call["args"]
    for flag in ("--session-id", "--resume"):
        if flag in args:
            return flag, args[args.index(flag) + 1]
    assert "--no-session-persistence" in args
    return None, None


def _bound_run(req, run_dir, role="coder", model="haiku"):
    async def go():
        with cli_sessions.bound(run_dir, role):
            return [r async for r in ClaudeCliLlm(model=model).generate_content_async(req)]

    return asyncio.run(go())[0]


def _phase(first="Fase implement de CR-001", turns=0):
    """Contenidos de ADK de una fase: prompt inicial + `turns` pares tool_call/tool_result."""
    contents = [types.Content(role="user", parts=[types.Part(text=first)])]
    for i in range(turns):
        contents += [
            types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(
                name="read_file", args={"relative_path": f"f{i}.py"}))]),
            types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
                name="read_file", response={"content": f"contenido {i}"}))]),
        ]
    return contents


def _req(contents):
    req = _request()
    req.contents = contents
    return req


def test_first_call_creates_the_role_session_and_saves_its_id(fake, tmp_path):
    cli = fake([_init(), _result({"kind": "tool_call", "tool": "read_file",
                                  "args": {"relative_path": "f0.py"}})])
    _bound_run(_req(_phase()), tmp_path)
    flag, sid = _session_args(cli.calls[0])
    assert flag == "--session-id" and "--no-session-persistence" not in cli.calls[0]["args"]
    record = cli_sessions.get(tmp_path, "coder")
    assert record["session_id"] == sid and record["model"] == "haiku" and record["calls"] == 1
    assert record["sent"] == 2  # el prompt + la respuesta del modelo
    # carpeta de trabajo estable y fuera del repo (no la temporal de cada llamada)
    assert Path(cli.calls[0]["cwd"]).resolve() != REPO
    assert json.loads((tmp_path / cli_sessions.FILE).read_text())["coder"]["session_id"] == sid


def test_next_turn_resumes_and_sends_only_what_is_new(fake, tmp_path):
    cli = fake([_init(), _result({"kind": "tool_call", "tool": "read_file",
                                  "args": {"relative_path": "f0.py"}})], _ok())
    _bound_run(_req(_phase()), tmp_path)
    sid = cli_sessions.get(tmp_path, "coder")["session_id"]
    _bound_run(_req(_phase(turns=1)), tmp_path)  # ADK agrega tool_call + tool_result
    assert _session_args(cli.calls[1]) == ("--resume", sid)
    stdin = cli.calls[1]["stdin"]
    assert stdin.startswith("[tool_result read_file]") and "contenido 0" in stdin
    assert "Fase implement" not in stdin  # el prompt de la fase ya esta en la sesion
    assert cli_sessions.get(tmp_path, "coder")["calls"] == 2


def test_a_new_phase_of_the_same_role_continues_the_session(fake, tmp_path):
    cli = fake(_ok(), _ok())
    _bound_run(_req(_phase("Fase implement de CR-001")), tmp_path)
    sid = cli_sessions.get(tmp_path, "coder")["session_id"]
    _bound_run(_req(_phase("Fase fix de CR-001")), tmp_path)
    assert _session_args(cli.calls[1]) == ("--resume", sid)
    stdin = cli.calls[1]["stdin"]
    assert stdin.startswith("[sistema]\nEmpieza una fase nueva") and "Fase fix" in stdin


def test_roles_and_change_requests_never_share_a_session(fake, tmp_path):
    cli = fake(_ok(), _ok(), _ok())
    _bound_run(_req(_phase()), tmp_path / "CR-001", role="coder")
    _bound_run(_req(_phase()), tmp_path / "CR-001", role="reviewer")
    _bound_run(_req(_phase()), tmp_path / "CR-002", role="coder")
    flags = [_session_args(c) for c in cli.calls]
    assert [f for f, _ in flags] == ["--session-id"] * 3
    assert len({sid for _, sid in flags}) == 3


def test_another_model_starts_a_new_session(fake, tmp_path):
    cli = fake(_ok(), _ok())
    _bound_run(_req(_phase()), tmp_path, model="haiku")
    _bound_run(_req(_phase()), tmp_path, model="sonnet")
    assert _session_args(cli.calls[1])[0] == "--session-id"
    assert cli_sessions.get(tmp_path, "coder")["model"] == "sonnet"


def test_a_lost_session_is_replaced_with_a_new_one(fake, tmp_path):
    cli = fake(_ok(), [], _ok("de nuevo"))
    _bound_run(_req(_phase()), tmp_path)
    old = cli_sessions.get(tmp_path, "coder")["session_id"]
    resp = _bound_run(_req(_phase(turns=1)), tmp_path)  # --resume sin result => sesion nueva
    assert _session_args(cli.calls[1]) == ("--resume", old)
    flag, new = _session_args(cli.calls[2])
    assert flag == "--session-id" and new != old
    assert "Fase implement" in cli.calls[2]["stdin"]  # la fase completa, otra vez
    assert resp.content.parts[0].text == "de nuevo"
    assert cli_sessions.get(tmp_path, "coder")["session_id"] == new


def test_a_subscription_limit_does_not_burn_the_session(fake, tmp_path):
    limit = [_init(), {"type": "rate_limit_event", "rate_limit_info": {
        "status": "rejected", "resetsAt": time.time() + 7200}},
        _result(text="limit", is_error=True)]
    cli = fake(_ok(), limit)
    _bound_run(_req(_phase()), tmp_path)
    sid = cli_sessions.get(tmp_path, "coder")["session_id"]
    with pytest.raises(CliLlmError, match="rate limit"):
        _bound_run(_req(_phase(turns=1)), tmp_path)
    assert len(cli.calls) == 2  # sin reintento con sesion nueva
    assert cli_sessions.get(tmp_path, "coder")["session_id"] == sid


@pytest.mark.parametrize("stderr", ["API Error: 529 overloaded_error",
                                    "Invalid API key · Please run /login"])
def test_overload_or_bad_key_on_resume_keeps_the_session(fake, tmp_path, stderr):
    cli = fake(_ok(), [_init()], code=1, stderr=stderr)
    _bound_run(_req(_phase()), tmp_path)
    sid = cli_sessions.get(tmp_path, "coder")["session_id"]
    with pytest.raises(CliLlmError):
        _bound_run(_req(_phase(turns=1)), tmp_path)
    assert len(cli.calls) == 2  # sin reintento con sesion nueva
    assert _session_args(cli.calls[1]) == ("--resume", sid)
    assert cli_sessions.get(tmp_path, "coder")["session_id"] == sid


def test_without_binding_nothing_is_persisted(fake):
    cli = fake(_ok())
    _run(_request())
    assert _session_args(cli.calls[0]) == (None, None)


def test_binding_reaches_the_phase_task_through_asyncio_run(tmp_path):
    async def inside():
        return cli_sessions.current()

    with cli_sessions.bound(tmp_path, "security"):
        assert asyncio.run(inside()) == (tmp_path, "security")
    assert cli_sessions.current() is None


def test_fingerprint_ignores_function_call_ids():
    a = types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(
        id="adk-1", name="read_file", args={"relative_path": "a"}))])
    b = types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(
        id="cli-2", name="read_file", args={"relative_path": "a"}))])
    assert content_text(a) == content_text(b)


def test_agents_cannot_write_the_sessions_file():
    from factory_app.tools import _is_engine_artifact

    assert _is_engine_artifact(cli_sessions.FILE)
