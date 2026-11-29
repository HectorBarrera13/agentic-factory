import type { Access, AgentOverride, ProjectConfig, ProviderId, ProviderInfo, RuntimeProviderId } from "@/lib/api";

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
