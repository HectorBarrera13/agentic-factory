import { Play, Signature } from "lucide-react";
import * as React from "react";
import { Button, Callout, Dialog, DialogContent, Field, Textarea } from "@/components/ui";
import { api, errorMessage, roleLabel, type ResumePoint, type RunState } from "@/lib/api";
import { useApp } from "@/lib/app-state";
import { cn } from "@/lib/utils";

/**
 * Reanudar desde el gate: un run escalado por agotar rondas DESPUES del gate del plan vuelve
 * a la implementacion en el MISMO intento (como una pausa): requisitos y plan siguen firmados.
 * Reintentar (intento nuevo, todos los gates) queda para cuando el CR cambia.
 * Firma quien puede firmar el gate del plan.
 */
export function ResumeDialog({
  open,
  onOpenChange,
  state,
  point,
  onResumed,
}: {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  state: RunState;
  point: ResumePoint;
  onResumed: () => void;
}) {
  const { signer, session, notify } = useApp();
  const cid = state.change_id;
  const [reason, setReason] = React.useState("");
  const [reset, setReset] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const [busy, setBusy] = React.useState(false);
  const roles = session?.project?.config.gates?.roles?.[point.gate] ?? ["tech lead"];
  const roleOk = Boolean(signer.profile) && roles.includes(signer.role);
  const cap = session?.project?.config.limits?.verify_rounds ?? 3;
  const damaged = point.damaged ?? [];

  React.useEffect(() => {
    if (!open) return;
    setReason("");
    setReset(false);
    setError(null);
  }, [open]);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!signer.profile) return;
    setBusy(true);
    setError(null);
    try {
      await api.resume(cid, { reason: reason.trim(), profile_id: signer.profile.id, role: signer.role, reset_code: reset });
      notify(`${cid}: reanudado desde el gate ${point.gate}. Pulsa Avanzar para continuar.`, "success");
      onOpenChange(false);
      onResumed();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const options: { value: boolean; title: string; body: string }[] = [
    {
      value: false,
      title: "Seguir con el código actual",
      body:
        (damaged.length ? `Primero restaura desde el commit base ${damaged.length === 1 ? "el archivo roto" : `los ${damaged.length} archivos rotos`}; el resto del código se conserva. ` : "") +
        `Vuelve a verificar lo que hay en la rama del run y, si falla, el Coder corrige con ${cap} rondas nuevas.`,
    },
    {
      value: true,
      title: "Reimplementar el plan desde el commit base",
      body: "Guarda la rama actual como «-reanudacion», devuelve el worktree al commit base y el Coder implementa el plan aprobado desde cero. Review y release vuelven a PENDING.",
    },
  ];

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        title={`Reanudar ${cid} desde el gate ${point.gate}`}
        description="Mismo intento, como una pausa: requisitos y plan siguen firmados y no se repiten intake ni planner. Usa Reintentar solo si el CR tiene que cambiar."
        className="w-[min(640px,96vw)]"
      >
        <form className="space-y-3" onSubmit={submit}>
          <Callout tone="danger" title="Escalado que se reanuda">
            <span className="break-words">{point.reason}</span>
          </Callout>
          {damaged.length ? (
            <Callout tone="warning" title="Archivos rotos en la rama del run">
              <p className="mb-1">El Coder no puede rehacer un archivo que ya no ve: vuelven a su versión del commit base antes de seguir.</p>
              <ul className="space-y-0.5">
                {damaged.map((d) => (
                  <li key={d.path} className="break-words">
                    <code className="font-mono">{d.path}</code> — {d.why}
                  </li>
                ))}
              </ul>
            </Callout>
          ) : null}
          <fieldset className="space-y-2">
            <legend className="mb-1 text-xs font-medium">¿Qué pasa con el código del run?</legend>
            {options.map((o) => (
              <label
                key={String(o.value)}
                className={cn(
                  "flex cursor-pointer gap-2 rounded-md border p-2.5 text-xs",
                  reset === o.value ? "border-primary bg-selected" : "border-border hover:bg-muted/40",
                )}
              >
                <input type="radio" name="resume-code" className="mt-0.5" checked={reset === o.value} onChange={() => setReset(o.value)} />
                <span>
                  <span className="block font-medium">{o.title}</span>
                  <span className="text-muted-foreground">{o.body}</span>
                </span>
              </label>
            ))}
          </fieldset>
          <Field label="Motivo (obligatorio, queda en la evidencia)">
            <Textarea aria-label="Motivo de la reanudación" className="min-h-14 font-sans" value={reason} onChange={(e) => setReason(e.target.value)} placeholder="Qué falló en la implementación y por qué se reanuda…" />
          </Field>
          {!signer.profile ? (
            <Callout tone="warning" title="Elige un perfil para firmar">Usa el selector de perfil en la barra inferior.</Callout>
          ) : !roleOk ? (
            <Callout tone="warning" title={`El rol «${roleLabel(signer.role)}» no puede reanudar`}>
              Reanudar desde el gate {point.gate} lo firma {roles.map(roleLabel).join(" / ")}.
            </Callout>
          ) : null}
          {error ? <Callout tone="danger">{error}</Callout> : null}
          <div className="flex items-center justify-between">
            <p className="flex items-center gap-1.5 text-xs text-muted-foreground">
              <Signature className="size-3.5" />
              {signer.profile ? (
                <>
                  Firma: <span className="font-medium text-foreground">{signer.profile.name} ({roleLabel(signer.role)})</span>
                </>
              ) : (
                "Sin firma"
              )}
            </p>
            <Button type="submit" loading={busy} disabled={!roleOk || !reason.trim()}>
              <Play /> Reanudar
            </Button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  );
}
