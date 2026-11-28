import {
  ExternalLink,
  GitBranch,
  Info,
  Play,
  RotateCcw,
  Save,
  SendHorizontal,
  Square,
  Trash2,
  Wand2,
} from "lucide-react";
import * as React from "react";
import { Badge, Button, buttonVariants, Callout, EmptyState, Field, Input } from "@/components/ui";
import { cmdText } from "@/features/settings/VerifyEditor";
import { StatusIcon } from "@/features/factory/StatusIcon";
import { api, errorMessage, type AppRunCandidate, type AppRunStatus } from "@/lib/api";
import { useApp, useLoad } from "@/lib/app-state";
import { statusLabel, statusTone } from "@/lib/phases";
import { cn } from "@/lib/utils";

const BASE = "base";
const MAX_LINES = 4000;
// eslint-disable-next-line no-control-regex
const ANSI = /\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07/g;

type Line = { seq: number; text: string };

/** Vista Ejecutar: corre la app del proyecto (rama del humano o worktree de un run). */
export function RunAppView() {
  const { tick, appTarget, setAppTarget, session, refreshSession, notify } = useApp();
  const target = appTarget ?? BASE;
  const listing = useLoad(() => api.appRuns(), [tick]);
  const config = listing.data?.config ?? session?.project?.config.run;
  const targets = listing.data?.targets ?? [];
  const status: AppRunStatus | undefined = listing.data?.items.find((i) => i.target === target);

  const [command, setCommand] = React.useState("");
  const [cwd, setCwd] = React.useState("");
  const [edited, setEdited] = React.useState(false);
  const [busy, setBusy] = React.useState<string | null>(null);
  const [candidates, setCandidates] = React.useState<AppRunCandidate[] | null>(null);
  const savedCommand = cmdText(config?.command ?? []);
  const savedCwd = config?.cwd ?? "";

  // el formulario sigue a la config mientras el humano no lo edita
  React.useEffect(() => {
    if (!edited) {
      setCommand(savedCommand);
      setCwd(savedCwd);
    }
  }, [savedCommand, savedCwd, edited]);

  const running = Boolean(status?.running);
  const dirty = command.trim() !== savedCommand || cwd.trim() !== savedCwd;

  const act = async (name: string, fn: () => Promise<unknown>) => {
    setBusy(name);
    try {
      await fn();
      await listing.reload();
    } catch (err) {
      notify(errorMessage(err), "danger");
    } finally {
      setBusy(null);
    }
  };

  const start = () =>
    act("start", () => api.appRunStart({ target, command: command.trim(), cwd: cwd.trim() }));
  const stop = () => act("stop", () => api.appRunStop(target));
  const restart = () =>
    act("restart", async () => {
      if (running) await api.appRunStop(target);
      await api.appRunStart({ target, command: command.trim(), cwd: cwd.trim() });
    });
  const save = () =>
    act("save", async () => {
      const cfg = session?.project?.config;
      if (!cfg) return;
      await api.saveConfig({ ...cfg, run: { ...cfg.run, command: command.trim(), cwd: cwd.trim() } });
      await refreshSession();
      setEdited(false);
      notify("Comando de inicio guardado", "success");
    });
  const detect = () =>
    act("detect", async () => {
      const r = await api.appRunCandidates(target);
      setCandidates(r.items);
      if (!r.items.length) notify("No se detectó un comando: escríbelo a mano", "info");
    });
  const pick = (c: AppRunCandidate) => {
    setCommand(cmdText(c.command));
    setCwd(c.cwd);
    setEdited(true);
    setCandidates(null);
  };

  return (
    <div className="flex h-full">
      <aside className="flex w-64 shrink-0 flex-col border-r border-border bg-sidebar">
        <div className="border-b border-border px-3 py-2.5">
          <span className="text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">Dónde ejecutar</span>
        </div>
        <div role="listbox" aria-label="Destino de ejecución" className="min-h-0 flex-1 space-y-0.5 overflow-auto p-1.5">
          {(targets.length ? targets : [{ id: BASE, label: "Tu rama", branch: null, status: null }]).map((t) => {
            const proc = listing.data?.items.find((i) => i.target === t.id);
            const selected = t.id === target;
            return (
              <button
                key={t.id}
                type="button"
                role="option"
                aria-selected={selected}
                onClick={() => setAppTarget(t.id === BASE ? null : t.id)}
                className={cn(
                  "flex w-full min-w-0 flex-col gap-0.5 rounded-md px-2.5 py-2 text-left transition-colors duration-150 hover:bg-accent",
                  selected && "bg-primary/10 text-foreground ring-1 ring-primary/40 hover:bg-primary/15",
                )}
              >
                <span className="flex min-w-0 items-center gap-2 text-xs font-semibold">
                  {t.status ? <StatusIcon status={t.status} /> : <GitBranch className="size-3 shrink-0" />}
                  <span className="truncate">{t.label}</span>
                  {proc?.running ? (
                    <span className="ml-auto flex items-center gap-1 text-[10px] font-medium text-success">
                      <span className="anim-breathe size-1.5 rounded-full bg-success" /> corriendo
                    </span>
                  ) : null}
                </span>
                <span className="truncate font-mono text-[10px] text-muted-foreground">
                  {t.branch ?? (t.id === BASE ? "carpeta del proyecto" : "")}
                </span>
                {t.status ? (
                  <Badge tone={statusTone(t.status)} className="w-fit">
                    {statusLabel(t.status)}
                  </Badge>
                ) : null}
              </button>
            );
          })}
        </div>
        <p className="border-t border-border px-3 py-2 text-[11px] text-muted-foreground">
          Los runs aparecen aquí mientras tienen worktree: pruébalos antes de completarlos.
        </p>
      </aside>

      <section className="flex min-w-0 flex-1 flex-col">
        <div className="space-y-3 border-b border-border px-5 py-4">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-sm font-semibold">Ejecutar la app</h2>
            {status ? <RunBadge status={status} /> : <Badge>sin ejecutar</Badge>}
            {status?.urls.length ? (
              <div className="ml-auto flex flex-wrap gap-1.5">
                {status.urls.slice(0, 3).map((url) => (
                  <a
                    key={url}
                    href={url}
                    target="_blank"
                    rel="noreferrer noopener"
                    className={buttonVariants({ size: "xs", variant: "outline" })}
                  >
                    <ExternalLink /> {url.replace(/^https?:\/\//, "")}
                  </a>
                ))}
              </div>
            ) : null}
          </div>
          <div className="grid grid-cols-[minmax(0,1fr)_10rem] gap-3">
            <Field label="Comando de inicio" hint="Sin shell; {python} = el intérprete de Factory Studio.">
              <Input
                aria-label="Comando de inicio"
                className="font-mono text-xs"
                placeholder="p. ej. npm run dev · uv run uvicorn app.main:app --reload"
                value={command}
                onChange={(e) => {
                  setCommand(e.target.value);
                  setEdited(true);
                }}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && command.trim() && !running) start();
                }}
              />
            </Field>
            <Field label="Carpeta">
              <Input
                aria-label="Carpeta de ejecución"
                className="font-mono text-xs"
                placeholder="(raíz)"
                value={cwd}
                onChange={(e) => {
                  setCwd(e.target.value);
                  setEdited(true);
                }}
              />
            </Field>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {running ? (
              <>
                <Button size="sm" variant="danger-outline" loading={busy === "stop"} onClick={stop}>
                  <Square /> Detener
                </Button>
                <Button size="sm" variant="outline" loading={busy === "restart"} onClick={restart}>
                  <RotateCcw /> Reiniciar
                </Button>
              </>
            ) : (
              <Button size="sm" loading={busy === "start"} disabled={!command.trim()} onClick={start}>
                <Play /> Iniciar
              </Button>
            )}
            <Button size="sm" variant="ghost" loading={busy === "detect"} onClick={detect}>
              <Wand2 /> Detectar
            </Button>
            <Button size="sm" variant="ghost" disabled={!dirty || !command.trim()} loading={busy === "save"} onClick={save}>
              <Save /> Guardar como predeterminado
            </Button>
          </div>
          {candidates?.length ? (
            <div className="anim-enter rounded-md border border-border bg-card p-1.5" role="list" aria-label="Comandos detectados">
              {candidates.map((c) => (
                <button
                  key={`${c.cwd}:${c.command.join(" ")}`}
                  type="button"
                  role="listitem"
                  onClick={() => pick(c)}
                  className="flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-xs transition-colors hover:bg-accent"
                >
                  <Badge tone={c.kind === "web" ? "info" : "neutral"}>{c.kind === "web" ? "web" : "app"}</Badge>
                  <span className="font-medium">{c.label}</span>
                  <span className="truncate font-mono text-muted-foreground">
                    {cmdText(c.command)}
                    {c.cwd ? ` · en ${c.cwd}/` : ""}
                  </span>
                </button>
              ))}
            </div>
          ) : null}
          {target !== BASE ? (
            <Callout tone="info" icon={<Info />}>
              Corre en el worktree de <span className="font-mono">{target}</span>, con sus cambios. Las dependencias
              no versionadas (<span className="font-mono">node_modules</span>, <span className="font-mono">.venv</span>) no
              vienen en el worktree: instálalas ahí primero si el comando las necesita.
            </Callout>
          ) : null}
        </div>
        <Console key={`${target}:${status?.started_at ?? 0}`} target={target} status={status} />
      </section>
    </div>
  );
}

function RunBadge({ status }: { status: AppRunStatus }) {
  if (status.running) {
    return (
      <Badge tone="success">
        <span className="anim-breathe size-1.5 rounded-full bg-success" /> corriendo · pid {status.pid}
      </Badge>
    );
  }
  if (status.stopped) return <Badge>detenido</Badge>;
  return <Badge tone={status.exit_code === 0 ? "neutral" : "danger"}>terminó · código {status.exit_code}</Badge>;
}

/** Salida del proceso: pide solo lo nuevo (`after`) mientras corre. */
function Console({ target, status }: { target: string; status?: AppRunStatus }) {
  const { notify } = useApp();
  const [lines, setLines] = React.useState<Line[]>([]);
  const [input, setInput] = React.useState("");
  const [follow, setFollow] = React.useState(true);
  const last = React.useRef(0);
  const box = React.useRef<HTMLDivElement>(null);
  const running = Boolean(status?.running);
  const exists = Boolean(status);

  React.useEffect(() => {
    if (!exists) return;
    let alive = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const poll = async () => {
      try {
        const out = await api.appRunOutput(target, last.current);
        if (!alive) return;
        if (out.lines.length) {
          last.current = out.lines[out.lines.length - 1].seq;
          setLines((prev) =>
            [...prev, ...out.lines.map((l) => ({ seq: l.seq, text: l.text.replace(ANSI, "") }))].slice(-MAX_LINES),
          );
        }
        if (out.status.running) timer = setTimeout(poll, 700);
        else if (out.lines.length) timer = setTimeout(poll, 300); // ultimo vaciado tras terminar
      } catch {
        if (alive) timer = setTimeout(poll, 2000);
      }
    };
    poll();
    return () => {
      alive = false;
      if (timer) clearTimeout(timer);
    };
  }, [target, exists, running]);

  React.useEffect(() => {
    if (follow && box.current) box.current.scrollTop = box.current.scrollHeight;
  }, [lines, follow]);

  const send = async () => {
    const text = input;
    setInput("");
    try {
      await api.appRunInput(target, text);
    } catch (err) {
      notify(errorMessage(err), "danger");
    }
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col bg-elevated">
      <div className="flex items-center gap-2 border-b border-border px-4 py-1.5 text-[11px] text-muted-foreground">
        <span className="font-semibold uppercase tracking-wide">Salida</span>
        {status ? <span className="truncate font-mono">{status.command}</span> : null}
        <div className="flex-1" />
        {!follow ? (
          <button type="button" className="rounded px-1.5 py-0.5 hover:bg-accent hover:text-foreground" onClick={() => setFollow(true)}>
            Seguir el final
          </button>
        ) : null}
        <button
          type="button"
          aria-label="Limpiar salida"
          title="Limpiar salida"
          className="rounded p-1 hover:bg-accent hover:text-foreground"
          onClick={() => setLines([])}
        >
          <Trash2 className="size-3.5" />
        </button>
      </div>
      {exists ? (
        <div
          ref={box}
          role="log"
          aria-label="Salida de la app"
          aria-live="polite"
          onScroll={(e) => {
            const el = e.currentTarget;
            setFollow(el.scrollHeight - el.scrollTop - el.clientHeight < 24);
          }}
          className="min-h-0 flex-1 overflow-auto px-4 py-2 font-mono text-[12px] leading-relaxed"
        >
          {lines.map((l) => (
            <div
              key={l.seq}
              className={cn(
                "whitespace-pre-wrap break-words",
                l.text.startsWith("$ ") && "font-semibold text-primary",
                l.text.startsWith("> ") && "text-info",
                l.text.startsWith("[") && l.text.endsWith("]") && "text-muted-foreground italic",
                /\b(error|exception|traceback|failed)\b/i.test(l.text) && "text-danger",
              )}
            >
              {l.text || " "}
            </div>
          ))}
        </div>
      ) : (
        <EmptyState
          className="flex-1"
          icon={<Play />}
          title="Nada corriendo aquí"
          description="Escribe o detecta el comando de inicio y pulsa Iniciar. La salida (CLI, API o frontend) aparece aquí."
        />
      )}
      {running ? (
        <form
          className="flex items-center gap-2 border-t border-border px-4 py-2"
          onSubmit={(e) => {
            e.preventDefault();
            send();
          }}
        >
          <span className="font-mono text-xs text-muted-foreground">&gt;</span>
          <Input
            aria-label="Entrada para la app"
            className="h-8 font-mono text-xs"
            placeholder="Escribe una línea para la entrada estándar (apps de consola) y pulsa Enter"
            value={input}
            onChange={(e) => setInput(e.target.value)}
          />
          <Button type="submit" size="sm" variant="outline" aria-label="Enviar entrada">
            <SendHorizontal />
          </Button>
        </form>
      ) : null}
    </div>
  );
}
