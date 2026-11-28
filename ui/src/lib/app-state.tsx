import * as React from "react";
import { api, errorMessage, type Meta, type Profile, type SessionInfo } from "./api";
import { formatRoute, parseHash, type Route, type View } from "./route";

export type { View } from "./route";
export type Theme = "dark" | "light";

export interface ToastAction {
  label: string;
  onClick: () => void;
}

interface Toast {
  id: number;
  tone: "info" | "success" | "danger";
  text: string;
  /** ms visibles (la barra de tiempo del toast dura lo mismo) */
  ms: number;
  /** saliendo: animacion de salida antes de quitarlo */
  leaving: boolean;
  action?: ToastAction;
}

export interface Signer {
  profile: Profile | null;
  role: string;
}

interface AppState {
  session: SessionInfo | null;
  meta: Meta | null;
  loadError: string | null;
  refreshSession: () => Promise<void>;
  view: View;
  setView: (v: View) => void;
  theme: Theme;
  toggleTheme: () => void;
  signer: Signer;
  setSigner: (profileId: string | null, role?: string) => void;
  toasts: Toast[];
  notify: (text: string, tone?: Toast["tone"], action?: ToastAction) => void;
  dismissToast: (id: number) => void;
  /** Cambia cada vez que el backend reporta un cambio (SSE). */
  tick: number;
  /** Cambia cuando llega un resultado (o inicio) de probe de modelo. */
  probeTick: number;
  live: boolean;
  /** Run abierto en el tablero (compartido con el selector de raiz del editor). */
  selectedRun: string | null;
  setSelectedRun: (id: string | null) => void;
  openFile: (root: string, path: string) => void;
  pendingOpen: { root: string; path: string } | null;
  clearPendingOpen: () => void;
  /** Pestaña de Ajustes en la ruta (null = la de por defecto). */
  settingsTab: string | null;
  setSettingsTab: (tab: string) => void;
  /** El editor informa el archivo activo para que la ruta lo recuerde. */
  setCodeFile: (file: { root: string; path: string } | null) => void;
  /** Destino de la vista Ejecutar (null = rama base). */
  appTarget: string | null;
  setAppTarget: (target: string | null) => void;
  /** Abre la vista Ejecutar sobre un destino. */
  openAppRun: (target: string | null) => void;
}

const Ctx = React.createContext<AppState | null>(null);

export function useApp(): AppState {
  const ctx = React.useContext(Ctx);
  if (!ctx) throw new Error("useApp fuera de AppProvider");
  return ctx;
}

const LS_SIGNER = "factory.signer";
const LS_THEME = "factory.theme";

function readJson<T>(key: string, fallback: T): T {
  try {
    const raw = localStorage.getItem(key);
    return raw ? (JSON.parse(raw) as T) : fallback;
  } catch {
    return fallback;
  }
}

export function AppProvider({ children }: { children: React.ReactNode }) {
  const [session, setSession] = React.useState<SessionInfo | null>(null);
  const [meta, setMeta] = React.useState<Meta | null>(null);
  const [loadError, setLoadError] = React.useState<string | null>(null);
  const [route, setRoute] = React.useState<Route>(() => parseHash(window.location.hash));
  const view = route.view;
  const [theme, setTheme] = React.useState<Theme>(() =>
    readJson<Theme>(LS_THEME, window.matchMedia?.("(prefers-color-scheme: light)").matches ? "light" : "dark"),
  );
  const [signerRef, setSignerRef] = React.useState(() =>
    readJson<{ id: string | null; role: string }>(LS_SIGNER, { id: null, role: "" }),
  );
  const [toasts, setToasts] = React.useState<Toast[]>([]);
  const [tick, setTick] = React.useState(0);
  const [probeTick, setProbeTick] = React.useState(0);
  const [live, setLive] = React.useState(false);
  const selectedRun = route.run;
  // al recargar en #/code?root=&path= se vuelve a abrir ese archivo
  const [pendingOpen, setPendingOpen] = React.useState<{ root: string; path: string } | null>(() => route.file);

  const patchRoute = React.useCallback((patch: Partial<Route>) => {
    setRoute((r) => {
      const next = { ...r, ...patch };
      return formatRoute(next) === formatRoute(r) ? r : next;
    });
  }, []);
  const setView = React.useCallback((v: View) => patchRoute({ view: v }), [patchRoute]);
  const setSelectedRun = React.useCallback((id: string | null) => patchRoute({ run: id }), [patchRoute]);
  const setSettingsTab = React.useCallback((tab: string) => patchRoute({ tab }), [patchRoute]);
  const setAppTarget = React.useCallback((target: string | null) => patchRoute({ target }), [patchRoute]);
  const setCodeFile = React.useCallback(
    (file: { root: string; path: string } | null) => patchRoute({ file }),
    [patchRoute],
  );

  // ruta -> URL: cambiar de vista es una entrada del historial; lo demas la reemplaza
  const lastView = React.useRef(view);
  React.useEffect(() => {
    const hash = formatRoute(route);
    if (window.location.hash !== hash) {
      const url = `${window.location.pathname}${window.location.search}${hash}`;
      if (lastView.current !== route.view) window.history.pushState(null, "", url);
      else window.history.replaceState(null, "", url);
    }
    lastView.current = route.view;
  }, [route]);

  // URL -> ruta (atras/adelante o un hash pegado a mano)
  React.useEffect(() => {
    const onNav = () => {
      const next = parseHash(window.location.hash);
      setRoute((r) => (formatRoute(r) === formatRoute(next) ? r : next));
      if (next.file) setPendingOpen(next.file);
    };
    window.addEventListener("popstate", onNav);
    window.addEventListener("hashchange", onNav);
    return () => {
      window.removeEventListener("popstate", onNav);
      window.removeEventListener("hashchange", onNav);
    };
  }, []);

  const dismissToast = React.useCallback((id: number) => {
    // primero la animacion de salida, despues se quita
    setToasts((t) => t.map((x) => (x.id === id ? { ...x, leaving: true } : x)));
    window.setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), 180);
  }, []);

  const notify = React.useCallback(
    (text: string, tone: Toast["tone"] = "info", action?: ToastAction) => {
      const id = Date.now() + Math.random();
      const ms = action ? 8000 : tone === "danger" ? 7000 : 3500;
      setToasts((t) => [...t.slice(-4), { id, tone, text, ms, leaving: false, action }]);
      window.setTimeout(() => dismissToast(id), ms);
    },
    [dismissToast],
  );

  const refreshSession = React.useCallback(async () => {
    try {
      setSession(await api.session());
      setLoadError(null);
    } catch (err) {
      setLoadError(errorMessage(err));
    }
  }, []);

  React.useEffect(() => {
    refreshSession();
    api.meta().then(setMeta).catch((err) => setLoadError(errorMessage(err)));
  }, [refreshSession]);

  React.useEffect(() => {
    document.documentElement.classList.toggle("dark", theme === "dark");
    localStorage.setItem(LS_THEME, JSON.stringify(theme));
  }, [theme]);

  // Eventos en vivo: el backend emite un snapshot cuando cambia un estado de run o los CRs.
  React.useEffect(() => {
    if (typeof EventSource === "undefined") return;
    const source = new EventSource("/api/events");
    let lastRuns = "";
    let lastProbes: unknown = undefined;
    source.addEventListener("change", (ev) => {
      // los probes de modelos tienen su propio contador: no recargan tableros de runs
      let snap: Record<string, unknown> = {};
      try {
        snap = JSON.parse((ev as MessageEvent).data ?? "{}");
      } catch {
        /* snapshot ilegible: se trata como cambio de runs */
      }
      const { probes, ...runs } = snap;
      const runsKey = JSON.stringify(runs);
      if (runsKey !== lastRuns || !Object.keys(snap).length) setTick((t) => t + 1);
      if (probes !== lastProbes) setProbeTick((t) => t + 1);
      lastRuns = runsKey;
      lastProbes = probes;
    });
    source.onopen = () => setLive(true);
    source.onerror = () => setLive(false);
    return () => source.close();
  }, []);

  const profiles = session?.profiles ?? [];
  const profile = profiles.find((p) => p.id === signerRef.id) ?? null;
  const role = profile && profile.roles.includes(signerRef.role) ? signerRef.role : profile?.roles[0] ?? "";

  const setSigner = React.useCallback((id: string | null, nextRole?: string) => {
    const value = { id, role: nextRole ?? "" };
    setSignerRef(value);
    localStorage.setItem(LS_SIGNER, JSON.stringify(value));
  }, []);

  const value: AppState = {
    session,
    meta,
    loadError,
    refreshSession,
    view,
    setView,
    theme,
    toggleTheme: () => setTheme((t) => (t === "dark" ? "light" : "dark")),
    signer: { profile, role },
    setSigner,
    toasts,
    dismissToast,
    notify,
    tick,
    probeTick,
    live,
    selectedRun,
    setSelectedRun,
    openFile: (root, path) => {
      setPendingOpen({ root, path });
      setView("code");
    },
    pendingOpen,
    clearPendingOpen: () => setPendingOpen(null),
    settingsTab: route.tab,
    setSettingsTab,
    setCodeFile,
    appTarget: route.target,
    setAppTarget,
    openAppRun: (target) => patchRoute({ view: "run", target }),
  };
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

/** Carga asincrona que se repite cuando cambian las dependencias (p. ej. `tick`). */
export function useLoad<T>(load: () => Promise<T>, deps: React.DependencyList) {
  const [data, setData] = React.useState<T | null>(null);
  const [error, setError] = React.useState<string | null>(null);
  const [loading, setLoading] = React.useState(true);
  const counter = React.useRef(0);
  const reload = React.useCallback(async () => {
    const n = ++counter.current;
    setLoading(true);
    try {
      const result = await load();
      if (n === counter.current) {
        setData(result);
        setError(null);
      }
    } catch (err) {
      if (n === counter.current) setError(errorMessage(err));
    } finally {
      if (n === counter.current) setLoading(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);
  React.useEffect(() => {
    reload();
  }, [reload]);
  return { data, error, loading, reload, setData };
}
