import { cn } from "@/lib/utils";

export interface NumberPreset {
  label: string;
  value: number;
}

const TEMPERATURE_PRESETS: NumberPreset[] = [
  { label: "Determinista", value: 0 },
  { label: "Bajo", value: 0.2 },
  { label: "Equilibrado", value: 0.7 },
];

/** Lo que realmente se envia (misma regla que el driver): recortado al rango nativo. */
export function effectiveTemperature(value: number, range: [number, number], supported: boolean | null | undefined) {
  if (supported === false) return null;
  return Math.min(Math.max(value, range[0]), range[1]);
}

/** Opcion numerica (barra + atajos + heredar). La temperatura es un caso. */
export function NumberField({
  label,
  noun,
  value,
  inherited,
  onChange,
  range,
  step = 0.05,
  presets = [],
  supported,
  disabledReason,
}: {
  label: string;
  /** nombre en minusculas para los avisos ("temperatura") */
  noun: string;
  /** null = hereda `inherited` */
  value: number | null;
  inherited?: number;
  onChange: (v: number | null) => void;
  /** rango nativo del proveedor efectivo */
  range: [number, number];
  step?: number;
  presets?: NumberPreset[];
  /** resultado del probe para el modelo efectivo (null/undefined = sin probar) */
  supported?: boolean | null;
  /** una regla del driver la desactiva (no se envia) */
  disabledReason?: string;
}) {
  const nullable = inherited !== undefined;
  const shown = value ?? inherited ?? 0;
  const applied = effectiveTemperature(shown, range, supported);
  const decimals = step < 1 ? Math.max(0, String(step).split(".")[1]?.length ?? 2) : 0;
  const preset = (p: NumberPreset) => {
    const on = value !== null && Math.abs(shown - p.value) < 1e-9;
    return (
      <button
        key={p.value}
        type="button"
        aria-pressed={on}
        onClick={() => onChange(p.value)}
        className={cn(
          "rounded border px-1.5 py-0.5 text-[11px] transition-colors",
          on ? "border-primary bg-selected text-primary" : "border-border hover:bg-accent",
        )}
      >
        {p.label} {p.value}
      </button>
    );
  };

  return (
    <div className={cn("space-y-1", disabledReason && "opacity-60")}>
      <div className="flex items-center gap-2">
        <input
          type="range"
          min={range[0]}
          max={range[1]}
          step={step}
          aria-label={label}
          value={Math.min(shown, range[1])}
          onChange={(e) => onChange(Number(e.target.value))}
          className={cn("min-w-24 flex-1 accent-[var(--primary)]", value === null && nullable && "opacity-50")}
        />
        <span className="flex shrink-0 items-center justify-end gap-1.5 whitespace-nowrap font-mono text-xs tabular-nums">
          {value === null && nullable ? (
            <span className="rounded-full border border-border bg-muted px-1.5 py-px font-sans text-[10px] text-muted-foreground">hereda</span>
          ) : null}
          {shown.toFixed(Math.max(2, decimals))}
        </span>
      </div>
      <div className="flex flex-wrap items-center gap-1">
        {presets.map(preset)}
        {nullable && value !== null ? (
          <button type="button" onClick={() => onChange(null)} className="rounded px-1.5 py-0.5 text-[11px] text-muted-foreground hover:bg-accent">
            Heredar
          </button>
        ) : null}
        <span className="text-[11px] text-muted-foreground">
          rango del proveedor {range[0]}–{range[1]}
        </span>
      </div>
      {disabledReason ? (
        <p className="text-[11px] text-warning">No se enviará: {disabledReason}.</p>
      ) : applied === null ? (
        <p className="text-[11px] text-warning">Este modelo no acepta {noun}: no se enviará (usa su valor fijo).</p>
      ) : applied !== shown ? (
        <p className="text-[11px] text-warning">Fuera del rango del proveedor: se aplicará {applied}.</p>
      ) : null}
    </div>
  );
}

/** Temperatura con sus atajos de siempre. */
export function TemperatureField(props: {
  label: string;
  value: number | null;
  inherited?: number;
  onChange: (v: number | null) => void;
  range: [number, number];
  supported?: boolean | null;
}) {
  return <NumberField {...props} noun="temperatura" presets={TEMPERATURE_PRESETS} />;
}
