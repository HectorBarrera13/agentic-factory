import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RunAppView } from "@/features/run/RunAppView";
import { api, type AppRunStatus, type ProjectConfig, type SessionInfo } from "@/lib/api";
import { AppProvider } from "@/lib/app-state";

const config = {
  agents: { provider: "gemini", model: "gemini-a", options: { temperature: 0.2 }, roles: {} },
  run: { command: ["npm", "run", "dev"], cwd: "ui" },
} as unknown as ProjectConfig;

const SESSION: SessionInfo = {
  project: { root: "C:/p/demo", name: "demo", configured: true, git: true, config },
  recent: [],
  profiles: [],
};

const META = {
  phases: [],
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
} as never;

const running: AppRunStatus = {
  target: "base",
  command: "npm run dev",
  cwd: "C:/p/demo/ui",
  running: true,
  pid: 42,
  exit_code: null,
  stopped: false,
  started_at: 1,
  ended_at: null,
  urls: ["http://localhost:5173/"],
  last_seq: 2,
};

const TARGETS = [
  { id: "base", label: "Tu rama", branch: "main", status: null },
  { id: "CR-001", label: "CR-001", branch: "factory/CR-001", status: "READY FOR HUMAN MERGE" },
];

beforeEach(() => {
  localStorage.clear();
  window.history.replaceState(null, "", "/#/run");
  vi.spyOn(api, "session").mockResolvedValue(SESSION);
  vi.spyOn(api, "meta").mockResolvedValue(META);
});

afterEach(() => vi.restoreAllMocks());

describe("Vista Ejecutar", () => {
  it("muestra el comando guardado, los destinos y arranca con lo escrito", async () => {
    vi.spyOn(api, "appRuns").mockResolvedValue({ items: [], config: config.run, targets: TARGETS });
    const start = vi.spyOn(api, "appRunStart").mockResolvedValue(running);
    render(<AppProvider><RunAppView /></AppProvider>);
    const input = await screen.findByLabelText("Comando de inicio");
    await waitFor(() => expect(input).toHaveValue("npm run dev"));
    expect(screen.getByLabelText("Carpeta de ejecución")).toHaveValue("ui");
    expect(screen.getByRole("option", { name: /CR-001/ })).toBeInTheDocument();
    expect(screen.getByText("Nada corriendo aquí")).toBeInTheDocument();
    await userEvent.clear(input);
    await userEvent.type(input, "npm start");
    await userEvent.click(screen.getByRole("button", { name: /Iniciar/ }));
    expect(start).toHaveBeenCalledWith({ target: "base", command: "npm start", cwd: "ui" });
  });

  it("con un proceso corriendo muestra la salida, la URL, la entrada y Detener", async () => {
    vi.spyOn(api, "appRuns").mockResolvedValue({ items: [running], config: config.run, targets: TARGETS });
    vi.spyOn(api, "appRunOutput").mockResolvedValue({
      lines: [
        { seq: 1, text: "$ npm run dev" },
        { seq: 2, text: "\u001b[32m  Local:\u001b[0m http://localhost:5173/" },
      ],
      truncated: false,
      status: { ...running, running: false },
    });
    const stop = vi.spyOn(api, "appRunStop").mockResolvedValue({ ...running, running: false, stopped: true });
    const input = vi.spyOn(api, "appRunInput").mockResolvedValue(running);
    render(<AppProvider><RunAppView /></AppProvider>);
    expect(await screen.findByText(/Local: http:\/\/localhost:5173\//)).toBeInTheDocument(); // sin ANSI
    expect(screen.getByRole("link", { name: /localhost:5173/ })).toHaveAttribute("href", "http://localhost:5173/");
    await userEvent.type(screen.getByLabelText("Entrada para la app"), "hola{Enter}");
    expect(input).toHaveBeenCalledWith("base", "hola");
    await userEvent.click(screen.getByRole("button", { name: /Detener/ }));
    expect(stop).toHaveBeenCalledWith("base");
  });

  it("Detectar propone comandos y elegir uno llena el formulario", async () => {
    vi.spyOn(api, "appRuns").mockResolvedValue({ items: [], config: { command: [], cwd: "" }, targets: TARGETS });
    vi.spyOn(api, "appRunCandidates").mockResolvedValue({
      items: [{ label: "FastAPI app.main", command: ["uv", "run", "uvicorn", "app.main:app"], cwd: "", kind: "web" }],
    });
    render(<AppProvider><RunAppView /></AppProvider>);
    await userEvent.click(await screen.findByRole("button", { name: /Detectar/ }));
    await userEvent.click(await screen.findByText("FastAPI app.main"));
    expect(screen.getByLabelText("Comando de inicio")).toHaveValue("uv run uvicorn app.main:app");
    expect(screen.getByRole("button", { name: /Guardar como predeterminado/ })).toBeEnabled();
  });
});
