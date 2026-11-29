import { Field, RichSelect } from "@/components/ui";
import { ProviderLogo } from "@/components/ProviderLogo";
import type { Access, ProjectConfig, Probes, ProviderId, ProviderInfo } from "@/lib/api";
import { accessOptions, accessReady, defaultAccess, keepDeclared, runtimeId } from "@/lib/providers";
import { cn } from "@/lib/utils";
import { ModelPicker } from "./ModelPicker";

const INHERIT = "__inherit";

/** Empresa del modelo, con su logo en el valor y en cada opcion. */
export function ProviderSelect({
  label,
  value,
  onChange,
  providers,
  inherit,
  inherited,
}: {
  label: string;
  value: ProviderId | "";
  onChange: (v: ProviderId | "") => void;
  providers: ProviderInfo[];
  /** etiqueta de la opcion "heredar" (solo por rol) */
  inherit?: string;
  /** proveedor que se usa cuando `value` hereda (para mostrar su logo) */
  inherited?: ProviderId;
}) {
  const options = [
    ...(inherit ? [{ value: INHERIT, label: inherit, icon: <ProviderLogo provider={inherited} decorative className="opacity-60" /> }] : []),
    ...providers.map((p) => ({
      value: p.id,
      label: p.label,
      icon: <ProviderLogo provider={p.id} decorative />,
      note: p.available ? undefined : "sin configurar",
    })),
  ];
  return (
    <RichSelect
      label={label}
      value={value || (inherit ? INHERIT : "")}
      muted={!value}
      options={options}
      onChange={(v) => onChange(v === INHERIT ? "" : (v as ProviderId))}
    />
  );
}

/** API o CLI: solo para empresas que tienen los dos. Solo se elige entre los accesos
 * configurados; uno sin configurar queda bloqueado. */
export function AccessSelect({
  label,
  provider,
  value,
  onChange,
  inherited,
}: {
  label: string;
  provider: ProviderInfo | undefined;
  value: Access;
  onChange: (v: Access) => void;
  /** el valor viene heredado del default: se muestra tenue */
  inherited?: boolean;
}) {
  if (!provider?.access.cli) return null;
  const options: { id: Access; text: string; title: string }[] = [
    { id: "api", text: "API", title: "Por la API con tu clave" },
    { id: "cli", text: "CLI", title: `Por ${provider.access.cli.label}, con la sesión iniciada en este equipo` },
  ];
  return (
    <div role="radiogroup" aria-label={label} className="inline-flex h-9 shrink-0 rounded-md border border-input bg-card p-0.5 dark:bg-background">
      {options.map((o) => {
        const ready = accessReady(provider, o.id);
        const on = value === o.id;
        // un acceso sin configurar no se puede elegir; si es el unico listo, el selector
        // queda como guia de cual se usa
        const locked = !ready && !on;
        return (
          <button
            key={o.id}
            type="button"
            role="radio"
            aria-checked={on}
            disabled={locked}
            title={o.title + (ready ? "" : " · sin configurar: configúralo en Proveedores")}
            onClick={() => onChange(o.id)}
            className={cn(
              "rounded px-3 text-xs font-medium transition-colors",
              on ? "bg-selected text-primary ring-1 ring-selected-ring" : "text-muted-foreground hover:bg-accent hover:text-foreground",
              on && inherited && "opacity-70",
              locked && "cursor-not-allowed opacity-40 hover:bg-transparent hover:text-muted-foreground",
              on && !ready && "text-warning ring-warning/50",
            )}
          >
            {o.text}
          </button>
        );
      })}
    </div>
  );
}

/** Proveedor → (API/CLI si tiene ambos) → modelo, para el valor por defecto de los agentes. */
export function DefaultAgentFields({
  agents,
  providers,
  probes,
  patch,
  labels,
  providersVersion,
  modelHint,
}: {
  agents: ProjectConfig["agents"];
  providers: ProviderInfo[];
  probes: Probes | null;
  patch: (fn: (c: ProjectConfig) => void) => void;
  labels: { provider: string; access: string; model: string };
  providersVersion?: number;
  modelHint?: string;
}) {
  const info = providers.find((p) => p.id === agents.provider);
  const access = agents.access ?? "api";
  return (
    <div className="grid grid-cols-[minmax(12rem,20rem)_minmax(0,1fr)] items-start gap-3">
      <Field label={info?.access.cli ? "Proveedor y acceso" : "Proveedor"}>
        <div className="flex min-w-0 items-center gap-2">
          <div className="min-w-0 flex-1">
            <ProviderSelect
              label={labels.provider}
              value={agents.provider}
              providers={providers}
              onChange={(v) =>
                patch((c) => {
                  if (!v || v === c.agents.provider) return;
                  const next = providers.find((p) => p.id === v);
                  c.agents.provider = v;
                  c.agents.access = defaultAccess(next);
                  c.agents.model = ""; // el nombre de otro proveedor no sirve: elegir de nuevo
                  // las opciones que el nuevo proveedor no declara se quitan
                  c.agents.options = keepDeclared(c.agents.options, accessOptions(next, c.agents.access).options) ?? {};
                  for (const o of Object.values(c.agents.roles ?? {})) if (o.provider === v) o.provider = null;
                })
              }
            />
          </div>
          <AccessSelect
            label={labels.access}
            provider={info}
            value={access}
            onChange={(v) =>
              patch((c) => {
                if (v === (c.agents.access ?? "api")) return;
                c.agents.access = v;
                c.agents.model = ""; // los modelos dependen del acceso
                c.agents.options = keepDeclared(c.agents.options, accessOptions(info, v).options) ?? {};
              })
            }
          />
        </div>
      </Field>
      <Field label="Modelo" hint={modelHint}>
        <ModelPicker
          label={labels.model}
          provider={runtimeId(agents.provider, access, providers)}
          value={agents.model}
          onChange={(v) => patch((c) => (c.agents.model = v))}
          probes={probes}
          providersVersion={providersVersion}
        />
      </Field>
    </div>
  );
}
