import type { Access, AgentOverride, OptionCap, OptionRule, OptionSpec, OptionValue, Probes, ProjectConfig, ProviderId, ProviderInfo, RuntimeProviderId } from "@/lib/api";
import { probeKey } from "@/lib/api";

/** Id con el que se ejecuta (empresa, acceso): el del CLI de la empresa, o la propia empresa. */
export function runtimeId(provider: ProviderId, access: Access, providers: ProviderInfo[]): RuntimeProviderId {
  const cli = providers.find((p) => p.id === provider)?.access.cli;
  return access === "cli" && cli ? cli.id : provider;
}

/** Acceso listo: la API con su clave/URL, o el CLI encontrado en el PATH. */
export function accessReady(p: ProviderInfo | undefined, access: Access): boolean {
  if (!p) return false;
  return access === "cli" ? Boolean(p.access.cli?.found) : p.access.api.configured;
}

/** Al elegir una empresa: API si esta lista (o no hay CLI); si solo esta el CLI, CLI. */
export function defaultAccess(p: ProviderInfo | undefined): Access {
  return p?.access.cli && !p.access.api.configured && p.access.cli.found ? "cli" : "api";
}

/** Acceso efectivo de un rol: el suyo; si cambia de empresa, API; si no, el del default. */
export function roleAccess(agents: ProjectConfig["agents"], o: AgentOverride): Access {
  if (o.access) return o.access;
  return o.provider && o.provider !== agents.provider ? "api" : (agents.access ?? "api");
}

/** Opciones (y reglas) que declara el driver de (empresa, acceso). */
export function accessOptions(p: ProviderInfo | undefined, access: Access): { options: OptionSpec[]; rules: OptionRule[] } {
  const a = access === "cli" ? p?.access.cli : p?.access.api;
  return { options: a?.options ?? [], rules: a?.rules ?? [] };
}

/** Quita las opciones que el nuevo proveedor/acceso no declara (al cambiarlo). */
export function keepDeclared<T extends OptionValue | null>(values: Record<string, T> | null | undefined, specs: OptionSpec[]): Record<string, T> {
  const keys = new Set(specs.map((s) => s.key));
  return Object.fromEntries(Object.entries(values ?? {}).filter(([k]) => keys.has(k)));
}

/** Resultado de la prueba del modelo por opcion (true/false; ausente = sin probar). */
export function optionsSupported(probes: Probes | null, provider: string, model: string): Record<string, boolean> {
  if (!model) return {};
  const hit = probes?.items[probeKey(provider, model)];
  if (!hit) return {};
  const out = { ...(hit.options_supported ?? {}) };
  if (!("temperature" in out) && hit.temperature_supported != null) out.temperature = hit.temperature_supported;
  return out;
}

/**
 * Las opciones del proveedor tal como las admite el modelo (misma regla que el backend,
 * `caps.narrow`): sin las que no tiene y con solo sus niveles. Lo desconocido se ofrece entero.
 */
export function narrowSpecs(specs: OptionSpec[], caps: Record<string, OptionCap> | undefined): { specs: OptionSpec[]; hidden: OptionSpec[] } {
  const out: OptionSpec[] = [];
  const hidden: OptionSpec[] = [];
  for (const s of specs) {
    const cap = caps?.[s.key];
    if (!cap || cap.supported === null) {
      out.push(s);
    } else if (cap.supported === false) {
      hidden.push(s);
    } else if (s.kind === "choice" && cap.choices) {
      const choices = (s.choices ?? []).filter((c) => c.value === s.unset || cap.choices!.includes(c.value));
      if (choices.some((c) => c.value !== s.unset)) out.push({ ...s, choices });
      else hidden.push(s);
    } else {
      out.push(s);
    }
  }
  return { specs: out, hidden };
}

const SOURCE_HINT: Record<NonNullable<OptionCap["source"]>, string> = {
  provider: "según el proveedor",
  catalog: "según models.dev",
  probe: "confirmado al probar",
};

/** De donde sale lo que se sabe de la opcion para este modelo. */
export function capHint(cap: OptionCap | undefined): string {
  return cap?.source && cap.supported !== null ? SOURCE_HINT[cap.source] : "sin confirmar para este modelo · usa Probar";
}
