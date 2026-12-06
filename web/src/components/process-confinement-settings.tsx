import { useEffect, useId, useState } from "react";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Switch } from "@/components/ui/switch";
import { ConfirmDialog } from "@/components/confirm-dialog";
import { callV1, confirmV1, type V1PendingConfirmation } from "@/lib/v1";
import { errorText } from "@/lib/use-action";

interface ExemptProject {
  project_id: string;
  name: string;
  reason: string;
}

interface ProcessConfinementView {
  mode: "off" | "enforced";
  source: "default" | "stored";
  host: { platform: string; mechanism: string; self_check: string; detail: string };
  policy: { applied_to_launches: boolean };
  exempt_projects?: ExemptProject[];
}

/** Operator-only global switch. It confirms before saving. Launches are not confined in this version. */
export function ProcessConfinementSettings() {
  const id = useId();
  const [view, setView] = useState<ProcessConfinementView | null>(null);
  const [enforced, setEnforced] = useState(false);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [asking, setAsking] = useState<V1PendingConfirmation | null>(null);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let alive = true;
    callV1<ProcessConfinementView>("/api/v1/process_confinement/get", {}).then((value) => {
      if (!alive) return;
      if ("status" in value) setError(value.impact);
      else { setView(value); setEnforced(value.mode === "enforced"); }
    }).catch((err: unknown) => { if (alive) setError(errorText(err)); });
    return () => { alive = false; };
  }, [attempt]);

  const finish = async (request: Promise<ProcessConfinementView | V1PendingConfirmation>) => {
    setSaving(true); setError(""); setSaved(false);
    try {
      const value = await request;
      if ("status" in value) setAsking(value);
      else { setView(value); setEnforced(value.mode === "enforced"); setAsking(null); setConfirming(false); setSaved(true); }
    } catch (err) { setError(errorText(err)); setAsking(null); }
    finally { setSaving(false); }
  };

  const dirty = view !== null && enforced !== (view.mode === "enforced");

  return <Card className="min-w-0 p-5">
    <h2 id={id} className="mb-3 text-base font-semibold">Process confinement</h2>
    <p className="mb-4 text-xs text-muted-foreground">
      The mode defaults to off, so current runs are unchanged. Enforced is stored for a later release.
      Nothing launches under the host policy in this version.
    </p>
    {view ? <div className="space-y-4">
      <div className="flex min-h-11 items-center gap-3 text-sm">
        <Switch label="Enforce process confinement" checked={enforced} disabled={saving || confirming || !!asking}
          onChange={(checked) => { setEnforced(checked); setSaved(false); }} />
        <span>Enforce process confinement</span>
      </div>
      <p className="text-xs text-muted-foreground">{view.host.detail}</p>
      <div>
        <p className="text-xs font-medium">Exempt projects</p>
        {(view.exempt_projects ?? []).length === 0
          ? <p className="text-xs text-muted-foreground">No project is exempt.</p>
          : <ul className="text-xs text-muted-foreground">
            {(view.exempt_projects ?? []).map((item) => (
              <li key={item.project_id}>{item.name}: {item.reason}</li>
            ))}
          </ul>}
      </div>
      <Button type="button" disabled={saving || !dirty || confirming || !!asking} onClick={() => setConfirming(true)}>
        Save process confinement
      </Button>
      {saved && <p role="status" className="text-sm text-muted-foreground">Saved</p>}
    </div> : !error && <p role="status" className="text-sm text-muted-foreground">Loading…</p>}
    {error && <div className="mt-3 space-y-2">
      <p role="alert" className="break-words text-sm text-destructive">{error}</p>
      {!view && <Button variant="outline" onClick={() => { setError(""); setAttempt((value) => value + 1); }}>Retry</Button>}
    </div>}
    {confirming && !asking && <ConfirmDialog title="Confirm process confinement" onClose={() => { if (!saving) setConfirming(false); }}>
      <p className="text-sm">
        Store process confinement mode {enforced ? "enforced" : "off"}? The default is off, and this version does not confine launches.
      </p>
      <div className="flex gap-2">
        <Button disabled={saving} onClick={() => void finish(callV1<ProcessConfinementView>(
          "/api/v1/process_confinement/update", { mode: enforced ? "enforced" : "off" }))}>Save</Button>
        <Button variant="outline" disabled={saving} onClick={() => setConfirming(false)}>Cancel</Button>
      </div>
    </ConfirmDialog>}
    {asking && <ConfirmDialog title="Confirm process confinement" onClose={() => { if (!saving) setAsking(null); }}>
      <p className="whitespace-pre-wrap break-words text-sm">{asking.impact}</p>
      <div className="flex gap-2">
        <Button disabled={saving} onClick={() => void finish(confirmV1<ProcessConfinementView>(asking.confirmation_id, asking.session))}>Save</Button>
        <Button variant="outline" disabled={saving} onClick={() => setAsking(null)}>Cancel</Button>
      </div>
    </ConfirmDialog>}
  </Card>;
}
