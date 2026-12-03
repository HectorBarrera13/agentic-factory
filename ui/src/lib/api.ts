// Cliente de la API local de Factory Studio. Autenticacion: cookie HttpOnly (build servido
// por FastAPI) o header X-Factory-Token que agrega el proxy de Vite en desarrollo.

export type Json = Record<string, unknown>;

export interface Profile {
  id: string;
  name: string;
  roles: string[];
  /** Tenia roles que ya no estan en el catalogo (se quitaron al cargar). */
  incomplete?: boolean;
}

/** Empresa del modelo (lo que se elige en Ajustes). */
export type ProviderId = "gemini" | "anthropic" | "openai" | "ollama" | "openai_compatible";
/** Id de ejecucion: la empresa, o su acceso por CLI (`claude_cli`, `agy_cli`, `codex_cli`). */
export type RuntimeProviderId = ProviderId | "claude_cli" | "agy_cli" | "codex_cli";
/** Como se habla con la empresa: su API o su CLI con la sesion iniciada. */
export type Access = "api" | "cli";

export interface AgentOverride {
  provider?: ProviderId | null;
  /** null = hereda (el acceso del default si es la misma empresa; si no, API) */
  access?: Access | null;
  model?: string | null;
  /** solo las que cambian; cada clave ausente o null hereda la de `agents.options` */
  options?: Record<string, OptionValue | null> | null;
}

export type OptionValue = boolean | number | string;

/** Opcion de modelo que declara el driver (la UI la dibuja segun `kind`). */
export interface OptionSpec {
  key: string;
  label: string;
  kind: "number" | "choice" | "bool";
  /** valor si nadie lo elige; null = no se envia */
  default: OptionValue | null;
  help: string;
  min?: number | null;
  max?: number | null;
  step?: number | null;
  presets?: { label: string; value: number }[];
  choices?: { value: string; label: string }[];
  /** valor de una opcion `choice` que significa "no enviar nada" */
  unset?: string | null;
}

/** Si `when` cumple `op value`, `disables` no se envia (con su motivo). */
export interface OptionRule {
  when: string;
  op: "==" | "!=";
  value: OptionValue;
  disables: string;
  reason: string;
}

export interface ProviderStatus {
  has_key: boolean;
  key_source: "env" | "file" | "none";
  last4: string | null;
  url: string | null;
  url_source: "env" | "file" | "none";
}

export interface ApiAccess {
  needs_key: boolean;
  needs_url: boolean;
  key_optional: boolean;
  default_url: string | null;
  status: ProviderStatus;
  /** tiene la clave (o la URL) minima para usarse */
  configured: boolean;
  options: OptionSpec[];
  rules: OptionRule[];
}

export interface CliAccess {
  /** id de ejecucion del acceso por CLI */
  id: RuntimeProviderId;
  label: string;
  description: string;
  /** el ejecutable esta en el PATH */
  found: boolean;
  options: OptionSpec[];
  rules: OptionRule[];
}

export interface ProviderInfo {
  id: ProviderId;
  label: string;
  description: string;
  needs_key: boolean;
  needs_url: boolean;
  key_optional: boolean;
  temperature_range: [number, number];
  default_url: string | null;
  status: ProviderStatus;
  /** API siempre; CLI solo si la empresa tiene uno */
  access: { api: ApiAccess; cli: CliAccess | null };
  /** alguno de sus accesos esta listo */
  available: boolean;
}

export type ConnectionKind = "OK" | "INVALID_KEY" | "UNREACHABLE" | "ERROR" | "NO_KEY" | "NO_URL" | "NO_CLI";

export interface ConnectionTest {
  ok: boolean;
  kind: ConnectionKind;
  message: string;
  models: number;
}

/** Lo que un modelo concreto admite de una opcion (proveedor > models.dev > prueba). */
export interface OptionCap {
  /** null = no se sabe (se ofrece todo y "Probar" confirma) */
  supported: boolean | null;
  /** niveles del modelo (opciones choice); null = todos los del proveedor */
  choices: string[] | null;
  /** nivel que usa el modelo si no se envia nada */
  default: string | null;
  source: "provider" | "catalog" | "probe" | null;
}

export interface ModelEntry {
  id: string;
  label: string;
  created?: string | number | null;
  /** alias del CLI (no se sabe a que version apunta) */
  alias?: boolean;
  caps?: Record<string, OptionCap>;
}

export type ProbeStatus = "OK" | "NO_TOOLS" | "NO_ACCESS" | "QUOTA" | "INVALID_KEY" | "ERROR";

export interface ProbeResult {
  provider: string;
  model: string;
  status: ProbeStatus;
  message: string;
  temperature_supported: boolean | null;
  /** opciones probadas con el modelo: true = la acepto, false = la rechazo */
  options_supported?: Record<string, boolean>;
  at: number;
  seconds: number;
  /** "run": el resultado viene de una fase real que agoto la cuota, no de la prueba. */
  source?: "run";
}

export interface ModelInUse {
  provider: RuntimeProviderId;
  model: string;
  roles: string[];
  probe: ProbeResult | null;
}

export interface Probes {
  items: Record<string, ProbeResult>;
  running: string[];
  version: number;
}

export interface VerifyCommand {
  name: string;
  cmd: string[] | string;
  kind: string;
}

export interface ProjectConfig {
  paths: { change_requests: string; runs: string; worktrees: string; evidence: string };
  code: {
    source: string[];
    tests: string;
    readable: string[];
    never_write: string[];
    language: string;
  };
  docs: {
    requirements: string | null;
    spec: string | null;
    architecture: string | null;
    repo_map: string | null;
    always_include: string[];
  };
  verify: { commands: VerifyCommand[]; timeout: number };
  git: { base_branch: string; branch_prefix: string };
  /** Como se ejecuta la app (vista Ejecutar); command vacio = sin configurar. */
  run: { command: string[] | string; cwd: string; url?: string | null };
  agents: {
    provider: ProviderId;
    access: Access;
    model: string;
    /** opciones del modelo (temperatura, esfuerzo...); las declara el driver */
    options: Record<string, OptionValue>;
    roles: Record<string, AgentOverride>;
  };
  limits: { verify_rounds: number; review_rounds: number; clarification_rounds: number; attempts: number };
  gates: { roles: Record<string, string[]> };
  scanners: { semgrep_targets: string[] };
  ids: { acceptance: string; requirement: string };
}

export interface ProjectInfo {
  root: string;
  name: string;
  configured: boolean;
  git: boolean;
  config: ProjectConfig;
}

export interface SessionInfo {
  project: ProjectInfo | null;
  recent: string[];
  profiles: Profile[];
}

export interface Phase {
  id: string;
  label: string;
  artifact?: string;
  gate?: string;
}

export interface Meta {
  phases: Phase[];
  gates: string[];
  decisions: string[];
  verdicts: string[];
  agent_roles: string[];
  gate_keys: string[];
  verify_kinds: string[];
  languages: string[];
  role_catalog: string[];
  providers: { id: ProviderId; label: string; temperature_range: [number, number] }[];
  defaults: ProjectConfig;
}

export interface TreeEntry {
  name: string;
  path: string;
  type: "dir" | "file";
  secret?: boolean;
  children?: TreeEntry[];
}

export interface FileTree {
  root: string;
  readonly: boolean;
  truncated: boolean;
  entries: TreeEntry[];
}

export interface FileContent {
  path: string;
  readonly: boolean;
  secret: boolean;
  binary: boolean;
  content: string;
}

export interface ChangeRequest {
  change_id: string;
  file: string;
  title: string;
  has_run?: boolean;
  /** solo en la lista de archivados */
  archived?: boolean;
  archived_at?: string;
  archived_by?: string;
  status?: string;
}

/** Que se puede hacer con un CR ahora (lo decide el servidor). */
export interface CrLifecycle {
  editable: boolean;
  archivable: boolean;
  deletable: boolean;
  /** por que no se puede editar/archivar/eliminar, en palabras */
  reason: string;
}

export interface CrInfo extends CrLifecycle {
  change_id: string;
  file: string;
  body: string;
  frozen: boolean;
  retryable: boolean;
}

export interface Signature {
  profile_id: string;
  role: string;
}

export interface RunSummary {
  change_id: string;
  status: string;
  awaiting_gate: string;
  stop_reason: string;
  created_at?: string;
  attempt?: number;
  busy?: boolean;
  /** Pausado por un humano (se reanuda desde su ultimo checkpoint). */
  paused?: boolean;
}

export interface Outcome {
  kind: "running" | "done" | "awaiting" | "blocked" | "transient" | "error" | "paused";
  /** Se pidio pausa y el motor aun no corta (llamada al modelo cancelandose). */
  pausing?: boolean;
  status?: string;
  gate?: string;
  message?: string;
  mode?: string;
  at: number;
}

export interface Finding {
  id: string;
  severity: string;
  /** Bloqueante por su severidad (MUST FIX / HIGH). */
  blocking: boolean;
  decision: string | null;
  excerpt: string;
  /** Motivo del Human Reviewer para esta clasificacion. */
  reason?: string;
  /** Marcado "corregir en este ciclo" por el Human Reviewer. */
  human_blocking?: boolean;
  source?: "reviewer" | "human" | "security" | "scanner" | "";
  /** Aceptado en una ronda anterior (ya paso por un fix): admite RESOLVED. */
  fixed_before?: boolean;
}

/** Veredicto de un finding: solo la decision, o con motivo / "corregir en este ciclo". */
export type FindingVerdict = string | { decision: string; reason?: string; blocking?: boolean };

/** Finding propio del Human Reviewer (queda como HR-NN). */
export interface AddedFinding {
  severity: string;
  title: string;
  detail?: string;
  ac?: string;
  blocking?: boolean;
}

export interface Artifact {
  name: string;
  size: number;
  modified: number;
}

export interface RunState {
  change_id: string;
  status: string;
  awaiting_gate?: string;
  stop_reason?: string;
  human_gates: Record<string, string>;
  /** cause: por que fallo (environment / preexisting = no es del CR; change = del cambio) */
  verification?: { status: string; tests: number; failed: number; lint: string; cause?: string };
  /** Detenido SIN escalar: un fallo que no es del CR (modelo, entorno, fallos previos).
   *  Avanzar repite la fase; no gasta aclaraciones, rondas de fix ni intentos. */
  blocked?: { cause: BlockCause; phase: string; reason: string; at: string };
  review?: { status: string; must_fix: number; should_fix: number };
  security?: { status: string; high: number; medium: number };
  iterations?: number;
  branch?: string;
  base_commit?: string;
  /** Rama donde trabajaba el humano al crear el run: ahi vuelve el trabajo al completarlo. */
  source_branch?: string;
  worktree?: string | null;
  completion?: Completion;
  /** Pausa humana: el run quedo en `status` (su ultimo checkpoint). */
  paused?: { at: string; status: string; reason: string; worktree_reset: boolean };
  /** Intento actual del CR (1 si nunca se reintento). */
  attempt?: number;
  previous_attempts?: PreviousAttempt[];
  retry?: { by: string; role: string; reason: string; at: string; forced: boolean; cr_changed: boolean };
  resumes?: ResumeEntry[];
  /** Respuestas del PO a pedidos de aclaracion (acumuladas, con tope por intento). */
  po_clarifications?: { n: number; gate: string; reason: string; by: string; at: string }[];
  [key: string]: unknown;
}

export interface Completion {
  change_id: string;
  completed_at: string;
  completed_by: string;
  branch?: string;
  target_branch: string;
  merge_commit: string;
  worktree_removed: boolean;
  branch_deleted: boolean;
}

export interface AppRunStatus {
  target: string;
  command: string;
  cwd: string;
  running: boolean;
  pid: number;
  exit_code: number | null;
  stopped: boolean;
  started_at: number;
  ended_at: number | null;
  urls: string[];
  last_seq: number;
}

export interface AppRunTarget {
  id: string;
  label: string;
  branch: string | null;
  status: string | null;
}

export interface AppRunCandidate {
  label: string;
  command: string[];
  cwd: string;
  kind: "web" | "app";
  detail?: string;
}

export interface AppRunOutput {
  lines: { seq: number; text: string }[];
  truncated: boolean;
  status: AppRunStatus;
}

export interface PreviousAttempt {
  n: number;
  status: string;
  stop_reason: string;
  branch: string | null;
  archive: string;
  archived_at: string;
}

/** Evento de la actividad en vivo de un run (activity.jsonl). */
export interface ActivityEvent {
  seq: number;
  ts: string;
  kind: string;
  phase?: string;
  role?: string;
  agent?: string;
  provider?: string;
  model?: string;
  tool?: string;
  target?: string;
  command?: string;
  cmd_kind?: string;
  returncode?: number | null;
  gate?: string;
  roles?: string[];
  decision?: string;
  by?: string;
  fix?: "verify" | "review";
  n?: number;
  /** coder_retry: por qué la ronda no cerró (finish_fix contra el diff) */
  problems?: string[];
  cap?: number;
  ok?: boolean;
  tests?: number;
  failed?: number;
  duration_ms?: number;
  reason?: string;
  message?: string;
  status?: string;
  error?: string;
  recommendation?: string;
  /** fix_round: ids enviados al Coder; findings_resolved: ids cerrados por la re-review */
  findings?: number | string[];
  /** scan_end: los escaneres bloquean el release / cuales no corrieron */
  blocked?: boolean;
  degraded?: string[];
  /** blocked: causa del bloqueo; llm_retry: "phase" | "request" */
  cause?: BlockCause;
  scope?: "phase" | "request";
  delay_s?: number;
  /** verify_cmd_*: comando de la linea base (antes del Coder), no de la verificacion */
  kept_code?: boolean;
  baseline?: boolean;
  restored?: string[];
}

export interface DamagedFile {
  path: string;
  why: string;
  added: boolean;
}

export interface ResumePoint {
  gate: string;
  reason: string;
  /** archivos que la rama dejó como relleno o casi vacíos (se restauran del commit base) */
  damaged?: DamagedFile[];
}

export interface ResumeEntry {
  n: number;
  from_gate: string;
  stop_reason: string;
  by: string;
  reason: string;
  at: string;
  reset_code: boolean;
  saved_branch?: string | null;
  restored?: string[];
}

export type BlockCause =
  | "model_contract"
  | "verify_environment"
  | "verify_preexisting"
  | "coder_incomplete"
  | "coder_unresolved"
  | "reviewer_incomplete";

export const BLOCK_COPY: Record<BlockCause, string> = {
  model_contract: "El modelo no respondió con el contrato esperado",
  verify_environment: "Verificación bloqueada por el entorno o la configuración",
  verify_preexisting: "Lo que falla ya fallaba antes del cambio",
  coder_incomplete: "El Coder no cerró la ronda con un cierre válido",
  coder_unresolved: "El Coder declaró findings que no pudo resolver",
  reviewer_incomplete: "La re-review no juzgó los findings corregidos",
};

/** Fase abierta en este momento (solo mientras el run avanza). */
export interface LiveWork {
  phase: string;
  role?: string;
  provider?: string;
  model?: string;
  since: string;
  tool?: string;
  target?: string;
}

export interface RunDetail {
  change_id: string;
  state: RunState;
  busy: boolean;
  live?: LiveWork | null;
  outcome: Outcome | null;
  /** Escalado por rondas agotadas tras el plan: se reanuda en el mismo intento. */
  resume?: ResumePoint | null;
  artifacts: Artifact[];
  gate: {
    name: string;
    question: string;
    artifacts: string[];
    roles: string[];
    findings_roles: string[];
    /** Decision ya registrada; el motor la aplica en el siguiente "Avanzar". */
    recorded: { decision: string; reason: string; recorded_by: string; recorded_at: string } | null;
  } | null;
  /** resolved_by_review: cerrados por la re-review (veredicto verificado): no se clasifican */
  findings: { items: Finding[]; pending: string[]; resolved_by_review?: string[] };
  /** Decision de release del intento actual: su motivo explica el READY / NOT READY. */
  release?: ReleaseDecision | null;
  worktree: string | null;
}

export interface ReleaseDecision {
  decision: string;
  reason: string;
  recorded_by: string;
  recorded_at: string;
  final_status?: string;
}

/** Motivo del final de un intento: el del motor o, si cerro el release, el del Release Manager. */
export function stopReason(state: RunState, release?: ReleaseDecision | null): string {
  if (state.stop_reason) return state.stop_reason;
  if (release?.reason) return `Release ${release.decision} por ${release.recorded_by}: ${release.reason}`;
  return "";
}

export interface DiffFiles {
  base: string;
  branch: string;
  files: { status: string; path: string }[];
}

export interface Detected {
  config: ProjectConfig;
  notes: string[];
  has_config: boolean;
  /** Proyecto nuevo: ultimo modelo que paso la prueba (ya aplicado en config). */
  suggested_model?: { provider: ProviderId; access: Access; model: string };
}

export class ApiError extends Error {
  status: number;
  details?: unknown;
  /** Caso concreto del backend (p. ej. "attempts_exhausted") para reaccionar sin parsear. */
  code?: string;
  constructor(message: string, status: number, details?: unknown, code?: string) {
    super(message);
    this.status = status;
    this.details = details;
    this.code = code;
  }
}

async function request<T>(method: string, url: string, body?: unknown): Promise<T> {
  const res = await fetch(url, {
    method,
    credentials: "same-origin",
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const text = await res.text();
  let data: unknown = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = text;
  }
  if (!res.ok) {
    const obj = (data ?? {}) as { error?: string; detail?: unknown; details?: unknown; code?: string };
    let message = obj.error ?? `Error ${res.status}`;
    if (!obj.error && Array.isArray(obj.detail)) message = "Datos invalidos";
    throw new ApiError(message, res.status, obj.details ?? obj.detail, obj.code);
  }
  return data as T;
}

const q = (params: Record<string, string>) => new URLSearchParams(params).toString();
const enc = encodeURIComponent;

export const api = {
  session: () => request<SessionInfo>("GET", "/api/session"),
  meta: () => request<Meta>("GET", "/api/meta"),
  openProject: (path: string) => request<ProjectInfo>("POST", "/api/projects/open", { path }),
  detect: (path: string) => request<Detected>("POST", "/api/projects/detect", { path }),
  browse: () => request<{ path: string | null }>("POST", "/api/projects/browse"),
  saveConfig: (config: ProjectConfig) => request<ProjectInfo>("PUT", "/api/config", config),

  tree: (root: string) => request<FileTree>("GET", `/api/files/tree?${q({ root })}`),
  readFile: (root: string, path: string) =>
    request<FileContent>("GET", `/api/files/content?${q({ root, path })}`),
  writeFile: (root: string, path: string, content: string) =>
    request<{ path: string; bytes: number }>("PUT", `/api/files/content?${q({ root })}`, {
      path,
      content,
    }),
  gitStatus: () => request<{ files: { status: string; path: string }[] }>("GET", "/api/git/status"),

  crs: (archived = false) =>
    request<{ items: ChangeRequest[] }>("GET", archived ? "/api/crs?archived=true" : "/api/crs"),
  cr: (id: string) => request<CrInfo>("GET", `/api/crs/${enc(id)}`),
  archiveCr: (id: string, sig: Signature) =>
    request<{ change_id: string; archived_at: string; branch?: string; worktree_removed?: boolean }>(
      "POST",
      `/api/crs/${enc(id)}/archive`,
      sig,
    ),
  restoreCr: (id: string) => request<{ change_id: string }>("POST", `/api/crs/${enc(id)}/restore`),
  deleteCr: (id: string, confirm: string, sig: Signature) =>
    request<{ change_id: string; deleted: string[] }>("DELETE", `/api/crs/${enc(id)}`, { confirm, ...sig }),
  createCr: (change_id: string, title: string, body: string) =>
    request<{ file: string }>("POST", "/api/crs", { change_id, title, body }),
  updateCr: (id: string, body: string) =>
    request<{ file: string }>("PUT", `/api/crs/${enc(id)}`, { body }),

  runs: () => request<{ items: RunSummary[] }>("GET", "/api/runs"),
  startRun: (change_id: string) => request<RunState>("POST", "/api/runs", { change_id }),
  run: (id: string) => request<RunDetail>("GET", `/api/runs/${enc(id)}`),
  artifact: (id: string, name: string) =>
    request<{ name: string; content: string }>(
      "GET",
      `/api/runs/${enc(id)}/artifacts/${enc(name)}`,
    ),
  advance: (id: string, mode: "fake" | "adk") =>
    request<Outcome>("POST", `/api/runs/${enc(id)}/advance`, { mode }),
  pause: (id: string) => request<Outcome>("POST", `/api/runs/${enc(id)}/pause`),
  activity: (id: string, after = 0) =>
    request<{ items: ActivityEvent[]; last: number }>("GET", `/api/runs/${enc(id)}/activity?after=${after}`),
  resume: (id: string, body: { reason: string; profile_id: string; role: string; reset_code: boolean }) =>
    request<RunState>("POST", `/api/runs/${enc(id)}/resume`, body),
  retry: (id: string, body: { body: string; reason: string; profile_id: string; role: string; force?: boolean }) =>
    request<RunState>("POST", `/api/runs/${enc(id)}/retry`, body),
  decideGate: (id: string, gate: string, body: Json) =>
    request<Json>("POST", `/api/runs/${enc(id)}/gates/${enc(gate)}`, body),
  decideFindings: (id: string, body: Json) =>
    request<{ decisions: unknown[]; pending: string[]; added?: string[] }>(
      "POST",
      `/api/runs/${enc(id)}/findings`,
      body,
    ),
  diff: (id: string) => request<DiffFiles>("GET", `/api/runs/${enc(id)}/diff`),
  diffFile: (id: string, path: string) =>
    request<{ path: string; original: string; modified: string }>(
      "GET",
      `/api/runs/${enc(id)}/diff/file?${q({ path })}`,
    ),
  complete: (id: string, body: { profile_id: string; role: string }) =>
    request<Completion>("POST", `/api/runs/${enc(id)}/complete`, body),
  appRuns: () =>
    request<{ items: AppRunStatus[]; config: ProjectConfig["run"]; targets: AppRunTarget[] }>("GET", "/api/app-run"),
  appRunCandidates: (target: string) =>
    request<{ items: AppRunCandidate[] }>("GET", `/api/app-run/candidates?${q({ target })}`),
  appRunStart: (body: { target: string; command?: string[] | string; cwd?: string }) =>
    request<AppRunStatus>("POST", "/api/app-run/start", body),
  appRunStop: (target: string) => request<AppRunStatus>("POST", `/api/app-run/${enc(target)}/stop`),
  appRunInput: (target: string, text: string) =>
    request<AppRunStatus>("POST", `/api/app-run/${enc(target)}/input`, { text }),
  appRunOutput: (target: string, after = 0) =>
    request<AppRunOutput>("GET", `/api/app-run/${enc(target)}/output?${q({ after: String(after) })}`),
  cleanup: (id: string) => request<{ removed: boolean }>("POST", `/api/runs/${enc(id)}/cleanup`),
  exportEvidence: (id: string) =>
    request<{ files: string[]; dest: string }>("POST", `/api/runs/${enc(id)}/export`),

  profiles: () => request<{ items: Profile[] }>("GET", "/api/profiles"),
  createProfile: (name: string, roles: string[]) =>
    request<Profile>("POST", "/api/profiles", { name, roles }),
  updateProfile: (id: string, name: string, roles: string[]) =>
    request<Profile>("PUT", `/api/profiles/${enc(id)}`, { name, roles }),
  deleteProfile: (id: string) => request<{ deleted: boolean }>("DELETE", `/api/profiles/${enc(id)}`),

  providers: () => request<{ items: ProviderInfo[] }>("GET", "/api/providers"),
  saveProvider: (id: ProviderId, body: { api_key?: string; url?: string }) =>
    request<{ status: ProviderStatus; test: ConnectionTest }>("PUT", `/api/providers/${enc(id)}`, body),
  deleteProviderKey: (id: ProviderId) =>
    request<{ status: ProviderStatus }>("DELETE", `/api/providers/${enc(id)}/key`),
  testProvider: (id: RuntimeProviderId) => request<ConnectionTest>("POST", `/api/providers/${enc(id)}/test`),
  providerModels: (id: RuntimeProviderId, refresh = false) =>
    request<{ items: ModelEntry[]; error: { kind: ConnectionKind; message: string } | null }>(
      "GET",
      `/api/providers/${enc(id)}/models?${q({ refresh: String(refresh) })}`,
    ),
  modelCaps: (provider: RuntimeProviderId, model: string) =>
    request<Record<string, OptionCap>>("GET", `/api/models/caps?${q({ provider, model })}`),
  probes: () => request<Probes>("GET", "/api/models/probes"),
  modelsInUse: () => request<{ items: ModelInUse[] }>("GET", "/api/models/in-use"),
  probe: (provider: RuntimeProviderId, model: string) =>
    request<ProbeResult>("POST", "/api/models/probe", { provider, model }),
};

export const probeKey = (provider: string, model: string) => `${provider}:${model}`;

/** "tech lead" -> "Tech Lead" (los roles del catalogo se guardan en minusculas). */
export const roleLabel = (role: string) => role.replace(/\b\w/g, (c) => c.toUpperCase());

export function errorMessage(err: unknown): string {
  if (err instanceof ApiError) {
    if (Array.isArray(err.details) && err.details.length) {
      const items = err.details as { loc?: unknown[]; msg?: string }[];
      return `${err.message}: ${items
        .map((d) => `${(d.loc ?? []).join(".")} ${d.msg ?? ""}`.trim())
        .join("; ")}`;
    }
    return err.message;
  }
  return err instanceof Error ? err.message : String(err);
}
