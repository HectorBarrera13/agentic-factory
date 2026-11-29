import { Field } from "@/components/ui";
import type * as React from "react";
import type { OptionCap, OptionRule, OptionSpec, OptionValue, RuntimeProviderId } from "@/lib/api";
import { capHint, narrowSpecs } from "@/lib/providers";
import { cn } from "@/lib/utils";
import { useModelCaps } from "./ModelPicker";
import { NumberField } from "./TemperatureField";

/**
 * Controles de las opciones de modelo que declara el driver (temperatura, esfuerzo, ...).
 * No sabe de proveedores: dibuja segun `kind`, aplica las reglas que manda el backend y,
 * con `caps`, solo lo que admite el modelo elegido (con sus niveles y de donde sale el dato).
 */
export function OptionsFields({
  labelSuffix,
  specs,
  rules,
  values,
  inherited,
  onChange,
  supported,
  caps,
  layout = "field",
}: {
  /** se agrega a la etiqueta accesible de cada control ("por defecto", "coder"...) */
  labelSuffix: string;
  specs: OptionSpec[];
  rules: OptionRule[];
  /** valores propios (null/ausente = hereda en modo rol, o el default del driver) */
  values: Record<string, OptionValue | null | undefined>;
  /** modo rol: lo que heredaria cada opcion */
  inherited?: Record<string, OptionValue>;
  onChange: (key: string, value: OptionValue | null) => void;
  /** prueba del modelo por opcion (false = la rechazo) */
  supported: Record<string, boolean>;
  /** capacidades del modelo elegido (undefined = sin modelo: se muestra todo) */
  caps?: Record<string, OptionCap>;
  layout?: "field" | "row";
}) {
  const narrowed = narrowSpecs(specs, caps);
  const hidden = narrowed.hidden;
  specs = narrowed.specs;
  const hiddenNote = hidden.length ? (
    <p className="text-[11px] text-muted-foreground">
      Este modelo no usa {hidden.map((s) => s.label.toLowerCase()).join(", ")} ({capHint(caps?.[hidden[0].key])}): no se
      enviará.
    </p>
  ) : null;
  if (!specs.length) {
    if (hidden.length) {
      return layout === "row" ? <div className="grid grid-cols-[8rem_1fr] gap-3"><span />{hiddenNote}</div> : hiddenNote;
    }
    return layout === "row" ? null : (
      <p className="text-xs text-muted-foreground">Este proveedor no tiene opciones ajustables.</p>
    );
  }
  const nullable = inherited !== undefined;
  const shownOf = (s: OptionSpec): OptionValue | null => values[s.key] ?? inherited?.[s.key] ?? s.default;
  const shown = Object.fromEntries(specs.map((s) => [s.key, shownOf(s)]));
  const disabledBy = (key: string) =>
    rules.find((r) => {
      if (r.disables !== key || !(r.when in shown)) return false;
      const equal = shown[r.when] === r.value;
      return r.op === "==" ? equal : !equal;
    })?.reason;

  return (
    <>
      {specs.map((s) => {
        const own = values[s.key] ?? null;
        const cap = caps?.[s.key];
        const control = (
          <OptionControl
            spec={withModelDefault(s, cap)}
            hint={caps ? capHint(cap) : undefined}
            label={`${s.label} ${labelSuffix}`}
            own={own}
            shown={shown[s.key]}
            nullable={nullable}
            onChange={(v) => onChange(s.key, v)}
            supported={supported[s.key]}
            disabledReason={disabledBy(s.key)}
          />
        );
        return layout === "row" ? (
          <div key={s.key} className="grid grid-cols-[8rem_1fr] gap-3">
            <span className="pt-1 text-xs text-muted-foreground" title={s.help || undefined}>{s.label}</span>
            {control}
          </div>
        ) : (
          <Field key={s.key} label={s.label} hint={s.help || undefined}>
            {control}
          </Field>
        );
      })}
      {layout === "row" && hiddenNote ? <div className="grid grid-cols-[8rem_1fr] gap-3"><span />{hiddenNote}</div> : hiddenNote}
    </>
  );
}

/** "Por defecto" dice que nivel usara el modelo si se sabe ("Por defecto · Medio"). */
function withModelDefault(s: OptionSpec, cap: OptionCap | undefined): OptionSpec {
  if (s.kind !== "choice" || !cap?.default || !s.choices) return s;
  const named = s.choices.find((c) => c.value === cap.default)?.label ?? cap.default;
  return { ...s, choices: s.choices.map((c) => (c.value === s.unset ? { ...c, label: `${c.label} · ${named}` } : c)) };
}

function OptionControl({
  spec: s,
  hint,
  label,
  own,
  shown,
  nullable,
  onChange,
  supported,
  disabledReason,
}: {
  spec: OptionSpec;
  /** de donde sale lo que se sabe de la opcion para el modelo */
  hint?: string;
  label: string;
  own: OptionValue | null;
  shown: OptionValue | null;
  nullable: boolean;
  onChange: (v: OptionValue | null) => void;
  supported?: boolean;
  disabledReason?: string;
}) {
  const hintLine = hint ? <p className="text-[10px] text-muted-foreground">{hint}</p> : null;
  if (s.kind === "number") {
    return (
      <div className="space-y-0.5">
      <NumberField
        label={label}
        noun={s.label.toLowerCase()}
        value={typeof own === "number" ? own : null}
        inherited={nullable ? Number(shown ?? 0) : undefined}
        onChange={(v) => onChange(v ?? (nullable ? null : s.default))}
        range={[s.min ?? 0, s.max ?? 1]}
        step={s.step ?? 0.05}
        presets={s.presets ?? []}
        supported={supported}
        disabledReason={disabledReason}
      />
      {hintLine}
      </div>
    );
  }
  const choices = s.kind === "bool"
    ? [{ value: "true", label: "Sí" }, { value: "false", label: "No" }]
    : s.choices ?? [];
  const current = shown === null ? "" : String(shown);
  const inheritedOnly = nullable && own === null;
  return (
    <div className={cn("space-y-1", disabledReason && "opacity-60")}>
      <div className="flex flex-wrap items-center gap-1">
        <div role="radiogroup" aria-label={label} className="inline-flex flex-wrap rounded-md border border-input bg-card p-0.5 dark:bg-background">
          {choices.map((c) => {
            const on = current === c.value;
            return (
              <button
                key={c.value}
                type="button"
                role="radio"
                aria-checked={on}
                onClick={() => onChange(s.kind === "bool" ? c.value === "true" : c.value)}
                className={cn(
                  "rounded px-2.5 py-1 text-xs font-medium transition-colors",
                  on ? "bg-selected text-primary ring-1 ring-selected-ring" : "text-muted-foreground hover:bg-accent hover:text-foreground",
                  on && inheritedOnly && "opacity-70",
                )}
              >
                {c.label}
              </button>
            );
          })}
        </div>
        {inheritedOnly ? (
          <span className="rounded-full border border-border bg-muted px-1.5 py-px text-[10px] text-muted-foreground">hereda</span>
        ) : nullable ? (
          <button type="button" onClick={() => onChange(null)} className="rounded px-1.5 py-0.5 text-[11px] text-muted-foreground hover:bg-accent">
            Heredar
          </button>
        ) : null}
      </div>
      {disabledReason ? (
        <p className="text-[11px] text-warning">No se enviará: {disabledReason}.</p>
      ) : supported === false && current !== (s.unset ?? "") ? (
        <p className="text-[11px] text-warning">Este modelo no acepta {s.label.toLowerCase()}: no se enviará.</p>
      ) : null}
      {hintLine}
    </div>
  );
}

/** OptionsFields con las capacidades del modelo elegido (las mismas que usa el backend). */
export function ModelOptionsFields({
  runtime,
  model,
  providersVersion = 0,
  ...props
}: Omit<React.ComponentProps<typeof OptionsFields>, "caps"> & {
  runtime: RuntimeProviderId;
  model: string;
  providersVersion?: number;
}) {
  const caps = useModelCaps(runtime, model, providersVersion);
  return <OptionsFields {...props} caps={caps} />;
}
