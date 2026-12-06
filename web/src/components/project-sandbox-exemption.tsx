import { useEffect, useId, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { ConfirmDialog } from "@/components/confirm-dialog";
import { updateSandboxExemption, type Project, type SandboxExemptionSettings } from "@/lib/api";
import { confirmV1, type V1PendingConfirmation } from "@/lib/v1";

/** Saved through operator-only operations. It does not fetch on mount; the project already carries the value. */
export function ProjectSandboxExemption({ project }: { project: Project }) {
  const id = useId();
  const [exempt, setExempt] = useState(project.sandbox_exemption === "exempt");
  const [reason, setReason] = useState(project.sandbox_exemption_reason ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState(false);
  const [asking, setAsking] = useState<V1PendingConfirmation | null>(null);
  useEffect(() => {
    setExempt(project.sandbox_exemption === "exempt");
    setReason(project.sandbox_exemption_reason ?? "");
    setSaved(false);
    setError("");
  }, [project.project_id, project.sandbox_exemption, project.sandbox_exemption_reason]);

  const dirty = exempt !== (project.sandbox_exemption === "exempt")
    || (exempt && reason !== (project.sandbox_exemption_reason ?? ""));

  const apply = async (request: Promise<SandboxExemptionSettings | V1PendingConfirmation>) => {
    setBusy(true);
    setError("");
    setSaved(false);
    try {
      const result = await request;
      if ("status" in result) {
        setAsking(result);
        return;
      }
      setExempt(result.exemption === "exempt");
      setReason(result.reason ?? "");
      setAsking(null);
      setSaved(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setAsking(null);
    } finally {
      setBusy(false);
    }
  };

  const save = () => {
    if (!dirty || busy) return;
    void apply(updateSandboxExemption(project.project_id, exempt ? "exempt" : null, exempt ? reason : null));
  };

  return (
    <fieldset className="space-y-3 rounded-md border border-border px-3 py-3">
      <legend className="px-1 text-xs font-medium text-muted-foreground">Process confinement</legend>
      <div className="space-y-1">
        <label htmlFor={id} className="text-xs font-medium text-muted-foreground">Sandbox exemption</label>
        <select id={id} value={exempt ? "exempt" : "follow"} disabled={busy} aria-describedby={`${id}-help`}
          onChange={(event) => { setExempt(event.target.value === "exempt"); setSaved(false); }}
          className="flex h-9 pointer-coarse:h-11 w-full rounded-md border border-input bg-transparent px-3 py-1 text-sm text-foreground">
          <option value="follow">Follow the global mode</option>
          <option value="exempt">Exempt</option>
        </select>
        <p id={`${id}-help`} className="text-xs text-muted-foreground">
          An exemption needs a reason and is shown on the project. The global mode defaults to off, and this version does not confine launches.
        </p>
      </div>
      {exempt && (
        <div className="space-y-1">
          <label htmlFor={`${id}-reason`} className="text-xs font-medium text-muted-foreground">Reason</label>
          <Input id={`${id}-reason`} value={reason} disabled={busy} maxLength={200}
            onChange={(event) => { setReason(event.target.value); setSaved(false); }} />
        </div>
      )}
      {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
      <div className="flex flex-wrap items-center justify-end gap-2">
        {saved && <span role="status" className="mr-auto text-xs text-success">Sandbox exemption saved</span>}
        <Button type="button" size="sm" variant="outline" disabled={busy || !dirty} onClick={save}>
          Save sandbox exemption
        </Button>
      </div>
      {asking && <ConfirmDialog title="Confirm sandbox exemption" onClose={() => { if (!busy) setAsking(null); }}>
        <p className="whitespace-pre-wrap break-words text-sm">{asking.impact}</p>
        <div className="flex gap-2">
          <Button disabled={busy} onClick={() => void apply(confirmV1<SandboxExemptionSettings>(asking.confirmation_id, asking.session))}>Confirm</Button>
          <Button variant="outline" disabled={busy} onClick={() => setAsking(null)}>Cancel</Button>
        </div>
      </ConfirmDialog>}
    </fieldset>
  );
}
