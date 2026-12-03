"""Los 7 agentes ADK de la fabrica.

Cada rol se construye con una funcion `make_*_agent()`: el orquestador crea una instancia
NUEVA por fase (sin padre ni estado compartido) y `workflows.py` crea las suyas para el
playground. Las instancias de modulo (`intake_agent`, ...) existen solo para introspeccion
(tests de contratos/permisos) y nunca se ejecutan.

Configuracion comun:
- `disallow_transfer_*` no se toca: sin sub_agents y con padres no-LLM no hay destinos de
  transferencia; cada fase es una sesion aislada.
- Reintentos: los hace SOLO el backoff del orquestador (metricas + deteccion de cuota diaria),
  asi que el cliente genai se fija explicitamente a 1 intento.
- Modelo y temperatura por rol salen de `[agents]` del proyecto activo (temperatura baja
  por defecto: los roles son deterministas) y las instrucciones nombran sus areas reales.
"""

from google.adk.agents.llm_agent import LlmAgent

from . import drivers, loop_guard
from .audit import record_tool_call, record_tool_error, record_tool_start
from .context import project
from .finish_contract import finish_fix
from .models import build_llm
from .prompts import (
    CODER_INSTRUCTION,
    EVIDENCE_INSTRUCTION,
    INTAKE_INSTRUCTION,
    PLANNER_INSTRUCTION,
    REVIEWER_INSTRUCTION,
    SECURITY_INSTRUCTION,
    TEST_ANALYST_INSTRUCTION,
    render,
)
from .providers import model_caps
from .review_contract import finish_review
from .tools import (
    edit_product_file,
    inspect_git_diff,
    list_repo_files,
    read_repo_file,
    run_baseline_verification,
    run_security_scans_tool,
    write_product_file,
    write_run_evidence,
    write_test_file,
)

READ_TOOLS = [list_repo_files, read_repo_file]
ROLE_OF = {
    "IntakeAgent": "intake",
    "PlannerAgent": "planner",
    "CoderAgent": "coder",
    "TestAnalystAgent": "test_analyst",
    "ReviewerAgent": "reviewer",
    "SecurityAgent": "security",
    "EvidenceAgent": "evidence",
}


def model_settings(role: str) -> dict:
    """Proveedor, modelo y opciones pedidas/efectivas de un rol (va a la evidencia). Las
    resuelve el driver: rango nativo, lo que el modelo rechazo en su prueba y sus reglas."""
    agents = project().config.agents
    provider, model = agents.provider_model_for(role)
    resolved = drivers.get(provider).resolve(agents.options_for(role),
                                             model_caps(provider, model))
    return {"provider": provider, "model": model,
            "temperature_requested": agents.temperature_for(role),
            "temperature_effective": resolved.effective.get("temperature"),
            "options_requested": resolved.requested,
            "options_effective": resolved.effective,
            "options_notes": resolved.notes}


def _agent(name: str, description: str, instruction: str, tools: list, output_key: str):
    role = ROLE_OF[name]
    settings = model_settings(role)
    # solo lo que se envia de verdad (una opcion rechazada o desactivada no va)
    config = drivers.get(settings["provider"]).request_config(settings["options_effective"])
    return LlmAgent(
        name=name,
        model=build_llm(settings["provider"], settings["model"], settings["options_effective"]),
        description=description,
        instruction=render(instruction, project()),
        tools=list(tools),
        output_key=output_key,
        generate_content_config=config,
        # Auditoria: cada llamada a tool queda en runs/<CR>/tool-calls.jsonl.
        # loop_guard: la misma llamada repetida sin escribir nada -> pregunta, luego corte.
        before_tool_callback=[record_tool_start, loop_guard.before_tool],
        after_tool_callback=[record_tool_call, loop_guard.after_tool],
        on_tool_error_callback=record_tool_error,
    )


def make_intake_agent() -> LlmAgent:
    return _agent(
        "IntakeAgent",
        "Analyzes a Change Request and determines whether it is ready for planning.",
        INTAKE_INSTRUCTION,
        READ_TOOLS,
        "intake_report",
    )


def make_planner_agent() -> LlmAgent:
    return _agent(
        "PlannerAgent",
        "Creates an implementation plan without changing code.",
        # `?`: cada fase corre en una sesion ADK nueva (estado vacio); el intake ya llega en
        # el prompt. Sin `?` ADK lanza KeyError "Context variable not found".
        PLANNER_INSTRUCTION + "\n\nIntake report:\n{intake_report?}",
        READ_TOOLS,
        "implementation_plan",
    )


def make_coder_agent() -> LlmAgent:
    return _agent(
        "CoderAgent",
        "Implements an approved human plan with bounded write capability (src+tests only).",
        CODER_INSTRUCTION,
        [*READ_TOOLS, write_product_file, edit_product_file, finish_fix],
        "coder_report",
    )


def make_test_analyst_agent() -> LlmAgent:
    return _agent(
        "TestAnalystAgent",
        "Finds test gaps, adds authorized tests (tests/product only), reads evidence.",
        TEST_ANALYST_INSTRUCTION,
        [*READ_TOOLS, run_baseline_verification, write_test_file],
        "test_analysis",
    )


def make_reviewer_agent() -> LlmAgent:
    return _agent(
        "ReviewerAgent",
        "Independent read-only software reviewer.",
        REVIEWER_INSTRUCTION,
        [*READ_TOOLS, inspect_git_diff, finish_review],
        "review_report",
    )


def make_security_agent() -> LlmAgent:
    return _agent(
        "SecurityAgent",
        "Independent read-only security reviewer.",
        SECURITY_INSTRUCTION,
        [*READ_TOOLS, inspect_git_diff, run_security_scans_tool, finish_review],
        "security_report",
    )


def make_evidence_agent() -> LlmAgent:
    return _agent(
        "EvidenceAgent",
        "Consolidates evidence without making the final release decision.",
        EVIDENCE_INSTRUCTION,
        [*READ_TOOLS, write_run_evidence],
        "evidence_summary",
    )


AGENT_FACTORIES = {
    "intake_agent": make_intake_agent,
    "planner_agent": make_planner_agent,
    "coder_agent": make_coder_agent,
    "test_analyst_agent": make_test_analyst_agent,
    "reviewer_agent": make_reviewer_agent,
    "security_agent": make_security_agent,
    "evidence_agent": make_evidence_agent,
}

# Solo introspeccion (contratos/permisos); el orquestador usa AGENT_FACTORIES.
# Se construyen con el proyecto por defecto y, si su proveedor no esta configurado (sin
# clave), con Gemini: importar este modulo nunca debe fallar por credenciales.
def _introspection_project():
    from .context import default_project
    from .project import Project, ProjectConfig
    from .roles import FactoryError

    base = default_project()
    try:
        for role in ROLE_OF.values():
            build_llm(*base.config.agents.provider_model_for(role))
        return base
    except FactoryError:
        return Project(base.root, ProjectConfig.model_validate(
            {**base.config.model_dump(), "agents": {}}))


def _build_introspection():
    from .context import use_project

    with use_project(_introspection_project()):
        return [factory() for factory in AGENT_FACTORIES.values()]


(intake_agent, planner_agent, coder_agent, test_analyst_agent, reviewer_agent, security_agent,
 evidence_agent) = _build_introspection()
