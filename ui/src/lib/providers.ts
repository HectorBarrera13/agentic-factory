import type { Access, AgentOverride, OptionRule, OptionSpec, OptionValue, Probes, ProjectConfig, ProviderId, ProviderInfo, RuntimeProviderId } from "@/lib/api";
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
