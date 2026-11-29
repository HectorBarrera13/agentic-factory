import { Bot, FolderTree, GitBranch, KeyRound, Pencil, Plus, Save, ShieldCheck, Trash2, Undo2, Users } from "lucide-react";
import * as React from "react";
import {
  Badge,
  Button,
  Callout,
  Card,
  CardHeader,
  Dialog,
  DialogContent,
  Field,
  Input,
  ListInput,
  Select,
  Tabs,
  TabsContent,
  TabsList,
  TabsTrigger,
} from "@/components/ui";
import {
  api,
  errorMessage,
  roleLabel,
  type Access,
  type AgentOverride,
  type OptionValue,
  type Probes,
  type Profile,
  type ProjectConfig,
  type ProviderId,
  type ProviderInfo,
} from "@/lib/api";
import { useApp, useLoad } from "@/lib/app-state";
import { RoleIcon } from "@/lib/roles";
import { accessOptions, accessReady, keepDeclared, optionsSupported, roleAccess, runtimeId } from "@/lib/providers";
import { ModelPicker, resetModelCache } from "./ModelPicker";
import { ModelOptionsFields } from "./OptionsFields";
import { ProvidersPanel } from "./ProvidersPanel";
import { AccessSelect, DefaultAgentFields, ProviderSelect } from "./ProviderSelect";
import { VerifyEditor } from "./VerifyEditor";

const DEFAULT_CATALOG = ["product owner", "tech lead", "human reviewer", "reviewer", "release manager"];

const ROLE_LABEL: Record<string, string> = {
  intake: "Intake",
  planner: "Planner",
  coder: "Coder",
  test_analyst: "Test Analyst",
  reviewer: "Reviewer",
  security: "Security",
  evidence: "Evidence",
};

const GATE_LABEL: Record<string, string> = {
  requirements: "Gate requisitos",
  plan: "Gate plan",
  review: "Gate review",
  findings: "Clasificar findings",
  release: "Gate release",
};

const PROJECT_TABS = ["agents", "verify", "paths", "gates"];
const GLOBAL_TABS = ["providers", "profiles"];

export function SettingsView() {
  const { session, meta, refreshSession, notify, probeTick, settingsTab, setSettingsTab } = useApp();
  const saved = session?.project?.config ?? null;
  const [draft, setDraft] = React.useState<ProjectConfig | null>(saved);
  // pestaña desde la ruta (#/settings/<tab>); las de proyecto solo existen con proyecto
  const tabs = draft ? [...PROJECT_TABS, ...GLOBAL_TABS] : GLOBAL_TABS;
  const tab = settingsTab && tabs.includes(settingsTab) ? settingsTab : draft ? "agents" : "profiles";
  const [error, setError] = React.useState<string | null>(null);
  const [busy, setBusy] = React.useState(false);
  const [providersVersion, setProvidersVersion] = React.useState(0);
  const providers = useLoad(() => api.providers(), [providersVersion]);
  const probes = useLoad(() => api.probes(), [probeTick]);
  const providerChanged = () => {
    resetModelCache();
    setProvidersVersion((v) => v + 1);
  };

  React.useEffect(() => setDraft(saved), [saved]);

  const dirty = JSON.stringify(draft) !== JSON.stringify(saved);
  const patch = (fn: (c: ProjectConfig) => void) =>
    setDraft((c) => {
      if (!c) return c;
      const next = structuredClone(c);
      fn(next);
      return next;
    });

  const save = async () => {
    if (!draft) return;
    setBusy(true);
    setError(null);
    try {
      await api.saveConfig(draft);
      await refreshSession();
      notify("Ajustes guardados en .factory/config.toml; probando los modelos en uso…", "success");
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="flex h-full flex-col">
      <header className="flex items-center justify-between border-b border-border px-6 py-3">
        <div>
          <h1 className="text-base font-semibold">Ajustes</h1>
          <p className="text-xs text-muted-foreground">
            {session?.project ? (
              <>
                Configuración del flujo en <code>.factory/config.toml</code>. El orden de fases y
                gates es fijo.
              </>
            ) : (
              "Abre un proyecto para configurar su flujo."
            )}
          </p>
        </div>
        {draft ? (
          <div className="flex items-center gap-2">
            {dirty ? <Badge tone="warning">cambios sin guardar</Badge> : null}
            <Button variant="ghost" size="sm" disabled={!dirty} onClick={() => setDraft(saved)}>
              <Undo2 /> Descartar
            </Button>
            <Button size="sm" disabled={!dirty} loading={busy} onClick={save}>
              <Save /> Guardar
            </Button>
          </div>
        ) : null}
      </header>
      <Tabs value={tab} onValueChange={setSettingsTab} className="flex min-h-0 flex-1 flex-col">
        <TabsList className="px-6">
          {draft ? (
            <>
              <TabsTrigger value="agents"><Bot /> Agentes y límites</TabsTrigger>
              <TabsTrigger value="verify"><ShieldCheck /> Verificación</TabsTrigger>
              <TabsTrigger value="paths"><FolderTree /> Rutas y código</TabsTrigger>
              <TabsTrigger value="gates"><GitBranch /> Gates y git</TabsTrigger>
            </>
          ) : null}
          <TabsTrigger value="providers"><KeyRound /> Proveedores</TabsTrigger>
          <TabsTrigger value="profiles"><Users /> Perfiles</TabsTrigger>
        </TabsList>
        <div className="min-h-0 flex-1 overflow-auto px-6 py-5">
          <div className="mx-auto max-w-3xl space-y-4">
            {error ? <Callout tone="danger" title="No se guardó">{error}</Callout> : null}
            {draft ? (
              <>
                <TabsContent value="agents" className="space-y-4">
                  <AgentsPanel
                    draft={draft}
                    patch={patch}
                    roles={meta?.agent_roles ?? Object.keys(ROLE_LABEL)}
                    providers={providers.data?.items ?? []}
                    probes={probes.data}
                    providersVersion={providersVersion}
                  />
                  <Card>
                    <CardHeader title="Límites de rondas" description="Al agotarse, el run se escala a un humano (nunca se aprueba solo)." />
                    <div className="grid grid-cols-2 gap-3 p-4">
                      <Field label="Rondas de verificación → Coder Fix">
                        <Input type="number" min={1} max={10} value={draft.limits.verify_rounds} onChange={(e) => patch((c) => (c.limits.verify_rounds = Number(e.target.value)))} />
                      </Field>
                      <Field label="Rondas de review → Coder Fix">
                        <Input type="number" min={1} max={10} value={draft.limits.review_rounds} onChange={(e) => patch((c) => (c.limits.review_rounds = Number(e.target.value)))} />
                      </Field>
                      <Field label="Aclaraciones del PO por intento" hint="Al agotarse, el run se escala sin gate abierto: solo sigue con Reintentar.">
                        <Input type="number" min={1} max={10} value={draft.limits.clarification_rounds} onChange={(e) => patch((c) => (c.limits.clarification_rounds = Number(e.target.value)))} />
                      </Field>
                      <Field label="Intentos por CR" hint="Pasado el tope, Reintentar pide confirmación explícita.">
                        <Input type="number" min={1} max={10} value={draft.limits.attempts} onChange={(e) => patch((c) => (c.limits.attempts = Number(e.target.value)))} />
                      </Field>
                    </div>
                  </Card>
                </TabsContent>

                <TabsContent value="verify" className="space-y-4">
                  <Card>
                    <CardHeader title="Comandos de verificación" description="Se ejecutan en el worktree del run, en el entorno del proyecto, sin shell." />
                    <div className="space-y-4 p-4">
                      <VerifyEditor commands={draft.verify.commands} onChange={(cmds) => patch((c) => (c.verify.commands = cmds))} />
                      <Field label="Timeout por comando (s)" className="max-w-48">
                        <Input type="number" min={5} max={3600} value={draft.verify.timeout} onChange={(e) => patch((c) => (c.verify.timeout = Number(e.target.value)))} />
                      </Field>
                    </div>
                  </Card>
                  <Card>
                    <CardHeader title="Escáneres de seguridad" description="Semgrep solo escanea las rutas que existan." />
                    <div className="p-4">
                      <Field label="Objetivos de semgrep (vacío = código fuente)">
                        <ListInput value={draft.scanners.semgrep_targets} onChange={(v) => patch((c) => (c.scanners.semgrep_targets = v))} />
                      </Field>
                    </div>
                  </Card>
                </TabsContent>

                <TabsContent value="paths" className="space-y-4">
                  <Card>
                    <CardHeader title="Código" description="Solo estas áreas son escribibles por los agentes; .git, .factory y .env nunca." />
                    <div className="grid grid-cols-2 gap-3 p-4">
                      <Field label="Lenguaje">
                        <Select value={draft.code.language} onChange={(e) => patch((c) => (c.code.language = e.target.value))}>
                          {(meta?.languages ?? ["python", "javascript", "typescript", "other"]).map((l) => (
                            <option key={l}>{l}</option>
                          ))}
                        </Select>
                      </Field>
                      <Field label="Tests (escribible por Test Analyst)">
                        <Input value={draft.code.tests} onChange={(e) => patch((c) => (c.code.tests = e.target.value))} />
                      </Field>
                      <Field label="Código fuente (escribible por Coder)">
                        <ListInput value={draft.code.source} onChange={(v) => patch((c) => (c.code.source = v))} />
                      </Field>
                      <Field label="Solo lectura adicional">
                        <ListInput value={draft.code.readable} onChange={(v) => patch((c) => (c.code.readable = v))} />
                      </Field>
                      <Field label="Nunca escribir" className="col-span-2">
                        <ListInput value={draft.code.never_write} onChange={(v) => patch((c) => (c.code.never_write = v))} />
                      </Field>
                    </div>
                  </Card>
                  <Card>
                    <CardHeader title="Documentos de contexto" description="Fuente de verdad que leen los agentes." />
                    <div className="grid grid-cols-2 gap-3 p-4">
                      {(["requirements", "spec", "architecture", "repo_map"] as const).map((k) => (
                        <Field key={k} label={k}>
                          <Input value={draft.docs[k] ?? ""} onChange={(e) => patch((c) => (c.docs[k] = e.target.value || null))} />
                        </Field>
                      ))}
                    </div>
                  </Card>
                  <Card>
                    <CardHeader title="Carpetas de la fábrica" />
                    <div className="grid grid-cols-2 gap-3 p-4">
                      {(["change_requests", "runs", "worktrees", "evidence"] as const).map((k) => (
                        <Field key={k} label={k}>
                          <Input value={draft.paths[k]} onChange={(e) => patch((c) => (c.paths[k] = e.target.value))} />
                        </Field>
                      ))}
                    </div>
                  </Card>
                </TabsContent>

                <TabsContent value="gates" className="space-y-4">
                  <Card>
                    <CardHeader title="Roles autorizados por gate" description="Quien firma debe tener uno de estos roles en su perfil. Solo roles del catálogo; cada gate necesita al menos uno." />
                    <div className="divide-y divide-border">
                      {(meta?.gate_keys ?? Object.keys(GATE_LABEL)).map((g) => {
                        const current = draft.gates.roles[g] ?? [];
                        return (
                          <div key={g} className="grid grid-cols-[10rem_1fr] items-center gap-3 px-4 py-2">
                            <span className="text-sm">{GATE_LABEL[g] ?? g}</span>
                            <RoleChips
                              label={`Roles ${g}`}
                              catalog={meta?.role_catalog ?? DEFAULT_CATALOG}
                              value={current}
                              keepOne
                              onChange={(v) => patch((c) => (c.gates.roles[g] = v))}
                            />
                          </div>
                        );
                      })}
                    </div>
                  </Card>
                  <Card>
                    <CardHeader title="Git" description="Cada run trabaja en su worktree y rama propia; nunca se hace merge automático." />
                    <div className="grid grid-cols-2 gap-3 p-4">
                      <Field label="Rama base">
                        <Input value={draft.git.base_branch} onChange={(e) => patch((c) => (c.git.base_branch = e.target.value))} />
                      </Field>
                      <Field label="Prefijo de rama" hint="Debe terminar en /">
                        <Input value={draft.git.branch_prefix} onChange={(e) => patch((c) => (c.git.branch_prefix = e.target.value))} />
                      </Field>
                    </div>
                  </Card>
                </TabsContent>
              </>
            ) : null}
            <TabsContent value="providers">
              {providers.error ? <Callout tone="danger">{providers.error}</Callout> : null}
              {providers.data ? <ProvidersPanel providers={providers.data.items} onChanged={providerChanged} /> : null}
            </TabsContent>
            <TabsContent value="profiles">
              <ProfilesPanel />
            </TabsContent>
          </div>
        </div>
      </Tabs>
    </div>
  );
}

function ProfilesPanel() {
  const { session, meta, refreshSession, notify, signer, setSigner } = useApp();
  const profiles = session?.profiles ?? [];
  const catalog = meta?.role_catalog ?? DEFAULT_CATALOG;
  const [editing, setEditing] = React.useState<Profile | "new" | null>(null);

  const remove = async (p: Profile) => {
    try {
      await api.deleteProfile(p.id);
      if (signer.profile?.id === p.id) setSigner(null);
      await refreshSession();
    } catch (err) {
      notify(errorMessage(err), "danger");
    }
  };

  return (
    <Card>
      <CardHeader
        title="Perfiles locales"
        description="Identifican quién firma cada decisión como «Nombre (Rol)». No son autenticación; se guardan en ~/.agentic-factory."
        actions={
          <Button size="sm" onClick={() => setEditing("new")}>
            <Plus /> Perfil
          </Button>
        }
      />
      {profiles.length === 0 ? (
        <p className="px-4 py-6 text-center text-sm text-muted-foreground">
          Aún no hay perfiles. Crea uno con los roles que firmarás.
        </p>
      ) : (
        <div className="divide-y divide-border">
          {profiles.map((p) => (
            <div key={p.id} className="flex items-center gap-3 px-4 py-2.5">
              <div className="flex size-8 items-center justify-center rounded-full bg-primary/15 text-xs font-semibold text-primary">
                {p.name.slice(0, 2).toUpperCase()}
              </div>
              <div className="min-w-0 flex-1">
                <p className="text-sm font-medium">
                  {p.name}
                  {signer.profile?.id === p.id ? <Badge tone="success" className="ml-2">activo</Badge> : null}
                </p>
                <div className="mt-1 flex flex-wrap gap-1">
                  {p.roles.map((r) => (
                    <Badge key={r}>{roleLabel(r)}</Badge>
                  ))}
                  {p.incomplete ? (
                    <Badge tone="warning" title="Tenía roles que ya no están en el catálogo; edítalo y guárdalo.">
                      roles retirados: revisa el perfil
                    </Badge>
                  ) : null}
                </div>
              </div>
              {signer.profile?.id !== p.id && p.roles.length ? (
                <Button variant="outline" size="xs" onClick={() => setSigner(p.id)}>
                  Usar
                </Button>
              ) : null}
              <Button variant="ghost" size="icon" aria-label={`Editar ${p.name}`} onClick={() => setEditing(p)}>
                <Pencil />
              </Button>
              <Button variant="ghost" size="icon" aria-label={`Borrar ${p.name}`} onClick={() => remove(p)}>
                <Trash2 />
              </Button>
            </div>
          ))}
        </div>
      )}
      <ProfileDialog
        key={editing === "new" ? "new" : editing?.id ?? "none"}
        profile={editing}
        catalog={catalog}
        onClose={() => setEditing(null)}
      />
    </Card>
  );
}

function ProfileDialog({
  profile,
  catalog,
  onClose,
}: {
  profile: Profile | "new" | null;
  catalog: string[];
  onClose: () => void;
}) {
  const { refreshSession, setSigner, signer } = useApp();
  const existing = profile && profile !== "new" ? profile : null;
  const [name, setName] = React.useState(existing?.name ?? "");
  const [roles, setRoles] = React.useState<string[]>(existing?.roles.filter((r) => catalog.includes(r)) ?? []);
  const [error, setError] = React.useState<string | null>(null);
  const [busy, setBusy] = React.useState(false);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const saved = existing
        ? await api.updateProfile(existing.id, name, roles)
        : await api.createProfile(name, roles);
      if (!signer.profile) setSigner(saved.id);
      await refreshSession();
      onClose();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={profile !== null} onOpenChange={(v) => (!v ? onClose() : null)}>
      <DialogContent title={existing ? "Editar perfil" : "Nuevo perfil"} description="El nombre y el rol forman la firma de cada decisión.">
        <form className="space-y-4" onSubmit={submit}>
          <Field label="Nombre">
            <Input autoFocus value={name} onChange={(e) => setName(e.target.value)} placeholder="Ana López" />
          </Field>
          <div className="space-y-1.5">
            <p className="text-xs font-medium text-muted-foreground">Roles (catálogo de la fábrica)</p>
            <RoleChips label="Roles del perfil" catalog={catalog} value={roles} onChange={setRoles} />
          </div>
          {existing?.incomplete ? (
            <Callout tone="warning">Este perfil tenía roles que ya no existen; al guardar se quitan definitivamente.</Callout>
          ) : null}
          {error ? <Callout tone="danger">{error}</Callout> : null}
          <div className="flex justify-end">
            <Button type="submit" loading={busy} disabled={!name.trim() || !roles.length}>
              <Save /> Guardar
            </Button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  );
}

/** Selector de roles del catalogo (sin texto libre). `keepOne` impide quitar el ultimo. */
export function RoleChips({
  label,
  catalog,
  value,
  onChange,
  keepOne = false,
}: {
  label: string;
  catalog: string[];
  value: string[];
  onChange: (v: string[]) => void;
  keepOne?: boolean;
}) {
  return (
    <div role="group" aria-label={label} className="flex flex-wrap gap-1.5">
      {catalog.map((r) => {
        const on = value.includes(r);
        const locked = on && keepOne && value.length === 1;
        return (
          <button
            key={r}
            type="button"
            aria-pressed={on}
            disabled={locked}
            title={locked ? "Cada gate necesita al menos un rol" : undefined}
            onClick={() => onChange(on ? value.filter((x) => x !== r) : catalog.filter((x) => x === r || value.includes(x)))}
            className={
              "rounded-full border px-2.5 py-1 text-xs transition-colors disabled:cursor-not-allowed " +
              (on ? "border-primary bg-selected text-primary" : "border-border hover:bg-accent")
            }
          >
            {roleLabel(r)}
          </button>
        );
      })}
    </div>
  );
}

// ---------------------------------------------------------------- agentes
export { ProviderSelect } from "./ProviderSelect";

function AgentsPanel({
  draft,
  patch,
  roles,
  providers,
  probes,
  providersVersion,
}: {
  draft: ProjectConfig;
  patch: (fn: (c: ProjectConfig) => void) => void;
  roles: string[];
  providers: ProviderInfo[];
  probes: Probes | null;
  providersVersion: number;
}) {
  const a = draft.agents;
  const info = (id: ProviderId) => providers.find((p) => p.id === id);
  const defaultInfo = info(a.provider);
  const defaultAccessValue = a.access ?? "api";
  const defaultRuntime = runtimeId(a.provider, defaultAccessValue, providers);
  const defaultSpec = accessOptions(defaultInfo, defaultAccessValue);
  const defaultOptions = a.options ?? {};

  return (
    <>
      <Card>
        <CardHeader
          title="Proveedor y modelo por defecto"
          description="Lo usan todos los agentes salvo que se cambie por rol. Configura las claves y el CLI en la pestaña Proveedores."
        />
        <div className="space-y-3 p-4">
          {defaultInfo && !accessReady(defaultInfo, defaultAccessValue) ? (
            <Callout tone="warning">
              {defaultInfo.label} · {defaultAccessValue === "cli" ? "CLI" : "API"} aún no está configurado: los runs reales (adk) fallarán hasta agregar su acceso en Proveedores.
            </Callout>
          ) : null}
          <DefaultAgentFields
            agents={a}
            providers={providers}
            probes={probes}
            patch={patch}
            labels={{ provider: "Proveedor por defecto", access: "Acceso por defecto", model: "Modelo por defecto" }}
            providersVersion={providersVersion}
          />
          <ModelOptionsFields
            runtime={defaultRuntime}
            model={a.model}
            providersVersion={providersVersion}
            labelSuffix="por defecto"
            specs={defaultSpec.options}
            rules={defaultSpec.rules}
            values={defaultOptions}
            onChange={(key, v) =>
              patch((c) => {
                const next = { ...(c.agents.options ?? {}) };
                if (v === null) delete next[key];
                else next[key] = v;
                c.agents.options = next;
              })
            }
            supported={optionsSupported(probes, defaultRuntime, a.model)}
          />
        </div>
      </Card>
      <Card>
        <CardHeader title="Por agente" description="Vacío = hereda el valor por defecto. Si cambias el proveedor o el acceso de un agente, elige también su modelo." />
        <div className="divide-y divide-border">
          {roles.map((role) => {
            const o: AgentOverride = a.roles[role] ?? {};
            const provider = (o.provider || a.provider) as ProviderId;
            const access = roleAccess(a, o);
            const runtime = runtimeId(provider, access, providers);
            const ownModel = runtime !== defaultRuntime; // otro proveedor o acceso: su modelo
            const model = o.model || (ownModel ? "" : a.model);
            const spec = accessOptions(info(provider), access);
            // lo que heredaria cada opcion: el default del driver y encima las por defecto
            const inherited: Record<string, OptionValue> = {
              ...Object.fromEntries(spec.options.filter((x) => x.default !== null).map((x) => [x.key, x.default as OptionValue])),
              ...defaultOptions,
            };
            const specFor = (vendor: ProviderId, acc: Access) => accessOptions(info(vendor), acc).options;
            const set = (p: AgentOverride) =>
              patch((c) => {
                const next = { ...(c.agents.roles[role] ?? {}), ...p };
                if (next.provider === c.agents.provider) next.provider = null;
                if (next.access && next.access === roleAccess(c.agents, { ...next, access: null })) next.access = null;
                const opts = Object.fromEntries(Object.entries(next.options ?? {}).filter(([, v]) => v !== null && v !== undefined));
                next.options = Object.keys(opts).length ? opts : null;
                const empty = !next.provider && !next.access && !next.model && !next.options;
                if (empty) delete c.agents.roles[role];
                else c.agents.roles[role] = next;
              });
            return (
              <div key={role} className="space-y-2 px-4 py-3">
                <div className="grid grid-cols-[8rem_minmax(12rem,16rem)_minmax(0,1fr)] items-start gap-3">
                  <span className="flex min-w-0 items-center gap-2 pt-1.5 text-sm font-medium">
                    <RoleIcon role={role} size="sm" />
                    <span className="truncate" title={ROLE_LABEL[role] ?? role}>{ROLE_LABEL[role] ?? role}</span>
                  </span>
                  <div className="flex min-w-0 items-center gap-2">
                    <div className="min-w-0 flex-1">
                      <ProviderSelect
                        label={`Proveedor ${role}`}
                        value={o.provider ?? ""}
                        inherit={`Hereda · ${defaultInfo?.label ?? a.provider}`}
                        inherited={a.provider}
                        providers={providers}
                        onChange={(v) => {
                          const vendor = (v || a.provider) as ProviderId;
                          const acc = roleAccess(a, { ...o, provider: v || null, access: null });
                          set({
                            provider: v || null,
                            access: null,
                            model: v && v !== a.provider ? null : o.model ?? null,
                            options: keepDeclared(o.options, specFor(vendor, acc)),
                          });
                        }}
                      />
                    </div>
                    <AccessSelect
                      label={`Acceso ${role}`}
                      provider={info(provider)}
                      value={access}
                      inherited={!o.access}
                      onChange={(v) => v !== access && set({ access: v, model: null, options: keepDeclared(o.options, specFor(provider, v)) })}
                    />
                  </div>
                  <ModelPicker
                    label={`Modelo ${role}`}
                    provider={runtime}
                    value={o.model ?? ""}
                    placeholder={ownModel ? undefined : a.model}
                    onChange={(v) => set({ model: v || null })}
                    probes={probes}
                    providersVersion={providersVersion}
                  />
                </div>
                <ModelOptionsFields
                  runtime={runtime}
                  model={model}
                  providersVersion={providersVersion}
                  layout="row"
                  labelSuffix={role}
                  specs={spec.options}
                  rules={spec.rules}
                  values={o.options ?? {}}
                  inherited={inherited}
                  onChange={(key, v) => set({ options: { ...(o.options ?? {}), [key]: v } })}
                  supported={model ? optionsSupported(probes, runtime, model) : {}}
                />
              </div>
            );
          })}
        </div>
      </Card>
    </>
  );
}
