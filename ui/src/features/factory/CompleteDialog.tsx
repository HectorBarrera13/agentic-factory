import { GitBranch, GitMerge } from "lucide-react";
import * as React from "react";
import { Badge, Button, Callout, Dialog, DialogContent } from "@/components/ui";
import { api, errorMessage, type RunState } from "@/lib/api";
import { useApp, useLoad } from "@/lib/app-state";
import { useSignature } from "./CrEditor";

/**
 * Completar un run listo: trae los commits de su rama a la rama de la que partio
 * (merge --no-ff firmado por el Release Manager), quita el worktree y la rama del run.
 */
export function CompleteDialog({
  open,
  onOpenChange,
  state,
  onCompleted,
}: {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  state: RunState;
  onCompleted: () => void;
}) {
  const { session, signer, notify } = useApp();
  const sign = useSignature();
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const id = state.change_id;
  const target = state.source_branch ?? session?.project?.config.git?.base_branch ?? "main";
  const diff = useLoad(() => (open ? api.diff(id) : Promise.resolve(null)), [open, id]);
  const roles = session?.project?.config.gates?.roles?.release ?? ["release manager"];
  const canSign = Boolean(signer.profile) && roles.some((r) => signer.role.toLowerCase().includes(r));

  React.useEffect(() => {
    if (open) setError(null);
  }, [open]);

  const complete = async () => {
    const sig = sign();
    if (!sig) return;
    setBusy(true);
    setError(null);
    try {
      const r = await api.complete(id, { profile_id: sig.profile_id, role: sig.role });
      notify(
        (r.merge_commit
          ? `${id} completado: integrado en ${r.target_branch} (${r.merge_commit.slice(0, 7)})`
          : `${id} completado: no había cambios nuevos que integrar en ${r.target_branch}`) +
          (r.branch_deleted ? "; rama del run borrada." : "; la rama del run se conservó."),
        "success",
      );
      onOpenChange(false);
      onCompleted();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const files = diff.data?.files ?? [];
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        title={`Completar ${id}`}
        description="Trae el trabajo aceptado a tu rama y limpia el worktree del run."
        className="w-[min(520px,94vw)]"
      >
        <div className="space-y-3 text-sm">
          <div className="flex flex-wrap items-center gap-2 rounded-md border border-border bg-muted/60 px-3 py-2.5 text-xs">
            <Badge>
              <GitBranch className="size-3" /> {state.branch}
            </Badge>
            <GitMerge className="size-4 text-primary" aria-hidden />
            <Badge tone="info">
              <GitBranch className="size-3" /> {target}
            </Badge>
            <span className="text-muted-foreground">
              {diff.loading ? "contando cambios…" : `${files.length} archivo(s) cambiado(s)`}
            </span>
          </div>
          <ul className="list-disc space-y-1 pl-5 text-xs text-muted-foreground">
            <li>
              Se hace <span className="font-mono">git merge --no-ff {state.branch}</span> en{" "}
              <span className="font-mono">{target}</span> (la rama en la que estabas al crear el run).
            </li>
            <li>Si tienes cambios sin commitear en esa rama o hay conflictos, no se cambia nada y te lo decimos.</li>
            <li>Después se quitan el worktree y la rama del run; el run queda como Completado.</li>
          </ul>
          {!canSign ? (
            <Callout tone="warning" title="Firma el Release Manager">
              Elige en la barra inferior un perfil con rol {roles.join(" / ")} para completar.
            </Callout>
          ) : null}
          {error ? <Callout tone="danger" title="No se completó">{error}</Callout> : null}
          <div className="flex justify-end gap-2 pt-1">
            <Button variant="ghost" onClick={() => onOpenChange(false)}>
              Cancelar
            </Button>
            <Button onClick={complete} loading={busy} disabled={!canSign}>
              <GitMerge /> Completar en {target}
            </Button>
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}
