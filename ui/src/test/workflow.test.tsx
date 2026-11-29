import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RunBoard } from "@/features/factory/RunBoard";
import { OpenProjectDialog } from "@/features/project/OpenProject";
import {
  ApiError,
  api,
  type Meta,
  type ModelInUse,
  type ProjectConfig,
  type RunDetail,
  type RunState,
  type SessionInfo,
} from "@/lib/api";
import { AppProvider, useApp } from "@/lib/app-state";
import { formatRoute, parseHash } from "@/lib/route";

const config = {
  agents: { provider: "gemini", model: "gemini-a", options: { temperature: 0.2 }, roles: {} },
} as unknown as ProjectConfig;

const SESSION: SessionInfo = {
  project: { root: "C:/p/demo", name: "demo", configured: true, git: true, config },
  recent: [],
  profiles: [],
};

const META = {
  phases: [{ id: "intake", label: "Intake" }, { id: "plan", label: "Plan" }],
  gates: [],
  decisions: [],
  verdicts: [],
  agent_roles: [],
  gate_keys: [],
  verify_kinds: [],
  languages: [],
  role_catalog: [],
  providers: [],
  defaults: config,
} as Meta;

const runState = (over: Partial<RunState> = {}): RunState => ({
  change_id: "CR-001",
  status: "INTAKE_PENDING",
  human_gates: { requirements: "PENDING", plan: "PENDING", review: "PENDING", release: "PENDING" },
  ...over,
});

const detail = (over: Partial<RunDetail> = {}, st: Partial<RunState> = {}): RunDetail => ({
  change_id: "CR-001",
  state: runState(st),
  busy: false,
  outcome: null,
  artifacts: [],
  gate: null,
  findings: { items: [], pending: [] },
  worktree: null,
  ...over,
});

const model = (status: "OK" | "QUOTA" | null): ModelInUse => ({
  provider: "gemini",
  model: "gemini-a",
  roles: ["intake", "planner"],
  probe: status ? { provider: "gemini", model: "gemini-a", status, message: "429", temperature_supported: true, at: 1, seconds: 1 } : null,
});

function mockBase(run: RunDetail, models: ModelInUse[]) {
  vi.spyOn(api, "session").mockResolvedValue(SESSION);
  vi.spyOn(api, "meta").mockResolvedValue(META);
  vi.spyOn(api, "run").mockResolvedValue(run);
  vi.spyOn(api, "modelsInUse").mockResolvedValue({ items: models });
  vi.spyOn(api, "activity").mockResolvedValue({ items: [], last: 0 });
  vi.spyOn(api, "cr").mockResolvedValue({
    change_id: "CR-001", file: "crs/CR-001.md", body: "# CR-001", frozen: true, retryable: false,
    editable: false, archivable: false, deletable: false, reason: "el intake ya corrio",
  });
}

beforeEach(() => {
  localStorage.clear();
  window.history.replaceState(null, "", "/");
});
afterEach(() => vi.restoreAllMocks());

describe("ruteo por hash", () => {
  it("ida y vuelta de las rutas", () => {
    for (const hash of ["#/factory", "#/factory/CR-04", "#/settings/providers", "#/code?root=user&path=app%2Fx.py"]) {
      expect(formatRoute(parseHash(hash))).toBe(hash);
    }
    expect(parseHash("#/code?root=run%3ACR-1&path=a%2Fb.py").file).toEqual({ root: "run:CR-1", path: "a/b.py" });
    expect(parseHash("#/nada").view).toBe("factory");
  });

  it("al recargar conserva vista, run y pestaña; navegar escribe la URL", async () => {
    vi.spyOn(api, "session").mockResolvedValue(SESSION);
    vi.spyOn(api, "meta").mockResolvedValue(META);
    window.history.replaceState(null, "", "/?token=x#/settings/providers");
    function Probe() {
      const { view, settingsTab, selectedRun, setView, setSelectedRun } = useApp();
      return (
        <div>
          <span data-testid="where">{`${view}|${settingsTab}|${selectedRun}`}</span>
          <button
            onClick={() => {
              setView("factory");
              setSelectedRun("CR-07");
            }}
          >
            ir
          </button>
        </div>
      );
    }
    render(<AppProvider><Probe /></AppProvider>);
    expect(screen.getByTestId("where")).toHaveTextContent("settings|providers|null");
    await userEvent.click(screen.getByRole("button", { name: "ir" }));
    await waitFor(() => expect(window.location.hash).toBe("#/factory/CR-07"));
    expect(window.location.search).toBe("?token=x");
  });
});

describe("RunBoard", () => {
  it("el modo por defecto es el modelo real; la simulacion va segunda", async () => {
    mockBase(detail(), [model("OK")]);
    render(<AppProvider><RunBoard changeId="CR-001" /></AppProvider>);
    const select = await screen.findByLabelText("Modo de ejecución");
    const options = [...(select as HTMLSelectElement).options].map((o) => o.textContent);
    expect(options[0]).toMatch(/^Modelo real · gemini\/gemini-a/);
    expect(options[1]).toMatch(/Simulación/);
    expect(select).toHaveValue("adk");
  });

  it("avisa y pide confirmar antes de avanzar con un modelo que no paso la prueba", async () => {
    mockBase(detail(), [model("QUOTA")]);
    const advance = vi.spyOn(api, "advance").mockResolvedValue({ kind: "running", at: 1 });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    render(<AppProvider><RunBoard changeId="CR-001" /></AppProvider>);
    expect(await screen.findByText("Un modelo en uso no pasó la prueba")).toBeInTheDocument();
    expect(screen.getByText("sin cuota")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /Avanzar/ }));
    expect(confirm).toHaveBeenCalled();
    expect(advance).not.toHaveBeenCalled();
    confirm.mockReturnValue(true);
    await userEvent.click(screen.getByRole("button", { name: /Avanzar/ }));
    expect(advance).toHaveBeenCalledWith("CR-001", "adk");
    // en simulacion no hay modelo: ni aviso ni confirmacion
    await userEvent.selectOptions(screen.getByLabelText("Modo de ejecución"), "fake");
    expect(screen.queryByText("Un modelo en uso no pasó la prueba")).not.toBeInTheDocument();
    expect(localStorage.getItem("factory.mode")).toBe("fake");
  });

  it("un run en curso se puede pausar", async () => {
    mockBase(detail({ busy: true, outcome: { kind: "running", at: 1 } }), [model("OK")]);
    const pause = vi.spyOn(api, "pause").mockResolvedValue({ kind: "running", pausing: true, at: 1 });
    render(<AppProvider><RunBoard changeId="CR-001" /></AppProvider>);
    await userEvent.click(await screen.findByRole("button", { name: /Pausar/ }));
    expect(pause).toHaveBeenCalledWith("CR-001");
  });

  it("mientras corta muestra Pausando…", async () => {
    mockBase(detail({ busy: true, outcome: { kind: "running", pausing: true, at: 1 } }), [model("OK")]);
    render(<AppProvider><RunBoard changeId="CR-001" /></AppProvider>);
    expect(await screen.findByRole("button", { name: /Pausando/ })).toBeDisabled();
  });

  it("un run pausado muestra donde quedo y se reanuda", async () => {
    const paused = { at: "x", status: "IMPLEMENT_PENDING", reason: "pausado durante implement", worktree_reset: true };
    mockBase(detail({ outcome: { kind: "paused", at: 1 } }, { status: "IMPLEMENT_PENDING", paused }), [model("OK")]);
    const advance = vi.spyOn(api, "advance").mockResolvedValue({ kind: "running", at: 1 });
    render(<AppProvider><RunBoard changeId="CR-001" /></AppProvider>);
    expect(await screen.findByText(/Run pausado en/)).toBeInTheDocument();
    expect(screen.getByText(/se descartaron/)).toBeInTheDocument();
    expect(screen.getByText(/Pausada en/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Pausar/ })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /Reanudar/ }));
    expect(advance).toHaveBeenCalledWith("CR-001", "adk");
  });
});

describe("Escalado y Reintentar", () => {
  const PO = { id: "p1", name: "Ana", roles: ["product owner"] };
  const withPo = () => {
    vi.spyOn(api, "session").mockResolvedValue({ ...SESSION, profiles: [PO] });
    localStorage.setItem("factory.signer", JSON.stringify({ id: "p1", role: "product owner" }));
  };
  const mockRun = (st: Partial<RunState>) => {
    mockBase(detail({}, st), [model("OK")]);
    withPo();
    vi.spyOn(api, "cr").mockResolvedValue({ change_id: "CR-001", file: "crs/CR-001.md", body: "# CR-001\nviejo", frozen: true, retryable: true, editable: false, archivable: true, deletable: true, reason: "" });
  };

  it("Reintentar aparece en ESCALATED y NOT READY, no en READY", async () => {
    mockRun({ status: "READY FOR HUMAN MERGE" });
    const { unmount } = render(<AppProvider><RunBoard changeId="CR-001" /></AppProvider>);
    expect((await screen.findAllByText("Listo para completar")).length).toBeGreaterThan(0);
    expect(screen.queryByRole("button", { name: /Reintentar/ })).not.toBeInTheDocument();
    unmount();
    vi.restoreAllMocks();
    mockRun({ status: "NOT READY", stop_reason: "gate release: REJECTED" });
    render(<AppProvider><RunBoard changeId="CR-001" /></AppProvider>);
    expect(await screen.findByRole("button", { name: /Reintentar/ })).toBeInTheDocument();
  });

  it("un run READY ofrece Completar, que firma el Release Manager y llama al servidor", async () => {
    const RM = { id: "rm", name: "Rita", roles: ["release manager"] };
    mockBase(detail({ worktree: ".factory/worktrees/CR-001" }, {
      status: "READY FOR HUMAN MERGE", branch: "factory/CR-001", base_commit: "abc", source_branch: "feature/x",
    }), [model("OK")]);
    vi.spyOn(api, "session").mockResolvedValue({ ...SESSION, profiles: [RM] });
    localStorage.setItem("factory.signer", JSON.stringify({ id: "rm", role: "release manager" }));
    vi.spyOn(api, "diff").mockResolvedValue({ base: "abc", branch: "factory/CR-001", files: [{ status: "M", path: "a.py" }] });
    const complete = vi.spyOn(api, "complete").mockResolvedValue({
      change_id: "CR-001", completed_at: "x", completed_by: "Rita (Release Manager)", target_branch: "feature/x",
      merge_commit: "1234567890", worktree_removed: true, branch_deleted: true,
    });
    render(<AppProvider><RunBoard changeId="CR-001" /></AppProvider>);
    expect(await screen.findByRole("button", { name: /Probar en Ejecutar/ })).toBeInTheDocument();
    await userEvent.click((await screen.findAllByRole("button", { name: /^Completar$/ }))[0]);
    expect(await screen.findByText(/1 archivo\(s\) cambiado/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /Completar en feature\/x/ }));
    expect(complete).toHaveBeenCalledWith("CR-001", { profile_id: "rm", role: "release manager" });
  });

  it("un run COMPLETED dice dónde quedó integrado y ya no ofrece Completar", async () => {
    mockRun({
      status: "COMPLETED",
      branch: "factory/CR-001",
      completion: {
        change_id: "CR-001", completed_at: "x", completed_by: "Rita (Release Manager)", target_branch: "main",
        merge_commit: "abcdef1234", worktree_removed: true, branch_deleted: true, // pragma: allowlist secret
      },
    });
    render(<AppProvider><RunBoard changeId="CR-001" /></AppProvider>);
    expect(await screen.findByText(/Integrado en/)).toBeInTheDocument();
    expect(screen.getByText("abcdef1")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Completar$/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Reintentar/ })).not.toBeInTheDocument();
  });

  it("NOT READY por el release muestra el motivo del Release Manager", async () => {
    const release = {
      decision: "REJECTED",
      reason: "AC-03 no llega al navegador",
      recorded_by: "Ana (Release Manager)",
      recorded_at: "2026-11-28T06:34:51Z",
      final_status: "NOT READY",
    };
    mockBase(detail({ release }, { status: "NOT READY", stop_reason: "" }), [model("OK")]);
    withPo();
    vi.spyOn(api, "cr").mockResolvedValue({ change_id: "CR-001", file: "crs/CR-001.md", body: "# CR-001\nviejo", frozen: true, retryable: true, editable: false, archivable: true, deletable: true, reason: "" });
    render(<AppProvider><RunBoard changeId="CR-001" /></AppProvider>);
    expect(await screen.findByText(/Release REJECTED por Ana \(Release Manager\): AC-03 no llega al navegador/)).toBeInTheDocument();
    expect(screen.queryByText("Sin motivo registrado.")).not.toBeInTheDocument();
  });

  it("el escalado definitivo y el reanudable se explican distinto", async () => {
    mockRun({ status: "ESCALATED", stop_reason: "gate plan: REJECTED" });
    const { unmount } = render(<AppProvider><RunBoard changeId="CR-001" /></AppProvider>);
    expect(await screen.findByText(/no se reanuda/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Avanzar/ })).not.toBeInTheDocument();
    unmount();
    vi.restoreAllMocks();
    mockRun({
      status: "ESCALATED",
      awaiting_gate: "requirements",
      stop_reason: "intake: requiere clarificacion del Product Owner",
      po_clarifications: [{ n: 1, gate: "requirements", reason: "r1", by: "Ana (Product Owner)", at: "x" }],
    });
    render(<AppProvider><RunBoard changeId="CR-001" /></AppProvider>);
    expect(await screen.findByText(/reanudable/)).toBeInTheDocument();
    expect(screen.getByText(/Aclaraciones usadas: 1\/3/)).toBeInTheDocument();
    // reanudable: Avanzar sigue disponible (antes quedaba oculto por ser ESCALATED)
    expect(screen.getByRole("button", { name: /Avanzar/ })).toBeInTheDocument();
  });

  it("envia el CR editado, el motivo y la firma; el tope pide confirmar y fuerza", async () => {
    mockRun({ status: "ESCALATED", stop_reason: "gate plan: REJECTED", attempt: 3 });
    const retry = vi
      .spyOn(api, "retry")
      .mockRejectedValueOnce(new ApiError("ya lleva 3 intentos", 400, undefined, "attempts_exhausted"))
      .mockResolvedValueOnce(runState({ attempt: 4 }));
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    render(<AppProvider><RunBoard changeId="CR-001" /></AppProvider>);
    expect(await screen.findByText("Intento 3/3")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /Reintentar/ }));
    const editor = await screen.findByLabelText("Contenido del CR");
    await waitFor(() => expect(editor).toHaveValue("# CR-001\nviejo"));
    await userEvent.clear(editor);
    await userEvent.type(editor, "# CR-001 nuevo");
    await userEvent.type(screen.getByLabelText("Motivo del reintento"), "alcance aclarado");
    const buttons = screen.getAllByRole("button", { name: /Reintentar/ });
    await userEvent.click(buttons[buttons.length - 1]);
    await waitFor(() => expect(retry).toHaveBeenCalledTimes(2));
    const base = { body: "# CR-001 nuevo", reason: "alcance aclarado", profile_id: "p1", role: "product owner" };
    expect(retry).toHaveBeenNthCalledWith(1, "CR-001", { ...base, force: false });
    expect(confirm).toHaveBeenCalled();
    expect(retry).toHaveBeenNthCalledWith(2, "CR-001", { ...base, force: true });
  });
});

describe("Abrir proyecto", () => {
  it("Examinar… usa el explorador del sistema y analiza la carpeta elegida", async () => {
    vi.spyOn(api, "session").mockResolvedValue(SESSION);
    vi.spyOn(api, "meta").mockResolvedValue(META);
    vi.spyOn(api, "browse").mockResolvedValue({ path: "C:/p/otro" });
    const detect = vi.spyOn(api, "detect").mockResolvedValue({ config, notes: [], has_config: true });
    vi.spyOn(api, "openProject").mockResolvedValue(SESSION.project!);
    render(<AppProvider><OpenProjectDialog open onOpenChange={vi.fn()} /></AppProvider>);
    await userEvent.click(screen.getByRole("button", { name: /Examinar/ }));
    await waitFor(() => expect(detect).toHaveBeenCalledWith("C:/p/otro"));
  });

  it("cancelar el explorador no cambia nada", async () => {
    vi.spyOn(api, "session").mockResolvedValue(SESSION);
    vi.spyOn(api, "meta").mockResolvedValue(META);
    vi.spyOn(api, "browse").mockResolvedValue({ path: null });
    const detect = vi.spyOn(api, "detect");
    render(<AppProvider><OpenProjectDialog open onOpenChange={vi.fn()} /></AppProvider>);
    await userEvent.click(screen.getByRole("button", { name: /Examinar/ }));
    await waitFor(() => expect(api.browse).toHaveBeenCalled());
    expect(detect).not.toHaveBeenCalled();
  });
});
