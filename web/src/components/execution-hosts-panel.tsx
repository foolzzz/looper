import { useCallback, useEffect, useId, useState } from "react";
import { Activity, Loader2, Plus, RefreshCw, Server, Trash2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  deleteExecutionHost,
  listExecutionHosts,
  reapExecutionHostOrphans,
  runExecutionHostDoctor,
  upsertExecutionHost,
  type ExecutionHost,
  type ExecutionHostDoctorReport,
  type ExecutionHostDoctorStatus,
  type ExecutionHostKind,
  type ExecutionHostReapReport,
} from "@/lib/api";

const STATUS_VARIANT: Record<
  ExecutionHostDoctorStatus,
  "default" | "success" | "warning" | "destructive" | "outline"
> = {
  unknown: "outline",
  pass: "success",
  warn: "warning",
  fail: "destructive",
};

const KIND_LABEL: Record<ExecutionHostKind, string> = {
  local: "Local",
  ssh_devbox: "SSH / Remote DevBox",
  container_runner: "Container Runner",
  recipe: "Shell Recipe",
};

export function ExecutionHostsPanel({ projectId }: { projectId?: string }) {
  const id = useId();
  const [hosts, setHosts] = useState<ExecutionHost[]>([]);
  const [remoteEnabled, setRemoteEnabled] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [showAddForm, setShowAddForm] = useState(false);

  const [name, setName] = useState("");
  const [hostKind, setHostKind] = useState<ExecutionHostKind>("ssh_devbox");
  const [sshHost, setSshHost] = useState("");
  const [remoteWorkdir, setRemoteWorkdir] = useState("");
  const [containerImage, setContainerImage] = useState("");
  const [saving, setSaving] = useState(false);

  const [doctorHost, setDoctorHost] = useState<string | null>(null);
  const [doctorReport, setDoctorReport] = useState<ExecutionHostDoctorReport | null>(null);
  const [reaping, setReaping] = useState(false);
  const [reapReport, setReapReport] = useState<ExecutionHostReapReport | null>(null);

  const loadHosts = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const resp = await listExecutionHosts();
      setHosts(resp.hosts);
      setRemoteEnabled(resp.remote_execution_enabled);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadHosts();
  }, [loadHosts]);

  const handleAdd = async () => {
    if (!name.trim() || saving) return;
    setSaving(true);
    setError("");
    try {
      await upsertExecutionHost({
        name: name.trim(),
        host_kind: hostKind,
        ssh_host: sshHost.trim(),
        remote_workdir: remoteWorkdir.trim(),
        container_image: containerImage.trim(),
        broker_tunnel_required: hostKind !== "local",
      });
      setName("");
      setSshHost("");
      setRemoteWorkdir("");
      setContainerImage("");
      setShowAddForm(false);
      await loadHosts();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  const handleDoctor = async (target: string) => {
    if (doctorHost) return;
    setDoctorHost(target);
    setError("");
    try {
      const report = await runExecutionHostDoctor({
        host: target,
        ...(projectId ? { project_id: projectId } : {}),
        persist: true,
      });
      setDoctorReport(report);
      await loadHosts();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setDoctorHost(null);
    }
  };

  const handleDelete = async (target: string) => {
    setError("");
    try {
      await deleteExecutionHost(target);
      await loadHosts();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleReap = async (dryRun: boolean) => {
    if (reaping) return;
    setReaping(true);
    setError("");
    try {
      const res = await reapExecutionHostOrphans({ dry_run: dryRun, stale_minutes: 60 });
      setReapReport(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setReaping(false);
    }
  };

  return (
    <section
      aria-labelledby={`${id}-title`}
      className="space-y-4 rounded-lg border border-border bg-card px-5 py-4"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Server className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
          <h2 id={`${id}-title`} className="text-sm font-semibold">
            Remote Execution Hosts (--on &lt;host&gt;)
          </h2>
          <Badge variant={remoteEnabled ? "success" : "outline"}>
            {remoteEnabled ? "remote_execution: ON" : "remote_execution: OFF"}
          </Badge>
        </div>
        <div className="flex items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => void handleDoctor("local")}
            disabled={doctorHost !== null}
          >
            {doctorHost === "local" ? (
              <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
            ) : (
              <Activity className="mr-1.5 h-3.5 w-3.5" />
            )}
            Doctor (local)
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => void handleReap(true)}
            disabled={reaping}
          >
            {reaping ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : null}
            Scan Orphans
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => setShowAddForm((prev) => !prev)}
          >
            <Plus className="mr-1.5 h-3.5 w-3.5" />
            Add Host
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => void loadHosts()}
            disabled={loading}
            aria-label="Refresh execution hosts"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
          </Button>
        </div>
      </div>

      {error && (
        <div role="alert" className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
          {error}
        </div>
      )}

      {showAddForm && (
        <div className="space-y-3 rounded-md border border-border bg-muted/30 p-3">
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
            <Input
              aria-label="Host Name"
              placeholder="Host name (e.g. devbox-1)"
              value={name}
              onChange={(e) => setName(e.target.value)}
            />
            <select
              aria-label="Host Kind"
              className="h-9 rounded-md border border-input bg-background px-3 text-xs"
              value={hostKind}
              onChange={(e) => setHostKind(e.target.value as ExecutionHostKind)}
            >
              <option value="ssh_devbox">SSH / Remote DevBox</option>
              <option value="container_runner">Container Runner</option>
              <option value="recipe">Shell Recipe</option>
              <option value="local">Local</option>
            </select>
            {hostKind === "ssh_devbox" && (
              <Input
                aria-label="SSH Host"
                placeholder="SSH host (e.g. dev@devbox.example.com)"
                value={sshHost}
                onChange={(e) => setSshHost(e.target.value)}
              />
            )}
            {hostKind === "container_runner" && (
              <Input
                aria-label="Container Image"
                placeholder="Container image (e.g. ghcr.io/org/dev:latest)"
                value={containerImage}
                onChange={(e) => setContainerImage(e.target.value)}
              />
            )}
            <Input
              aria-label="Remote Workdir"
              placeholder="Remote workdir (e.g. /workspace)"
              value={remoteWorkdir}
              onChange={(e) => setRemoteWorkdir(e.target.value)}
            />
          </div>
          <div className="flex justify-end gap-2">
            <Button type="button" variant="ghost" size="sm" onClick={() => setShowAddForm(false)}>
              Cancel
            </Button>
            <Button type="button" size="sm" onClick={() => void handleAdd()} disabled={saving || !name.trim()}>
              {saving ? "Saving..." : "Save Host"}
            </Button>
          </div>
        </div>
      )}

      {loading ? (
        <div className="flex items-center gap-2 text-xs text-muted-foreground">
          <Loader2 className="h-3.5 w-3.5 animate-spin" />
          Loading execution hosts...
        </div>
      ) : hosts.length === 0 ? (
        <p className="text-xs text-muted-foreground">
          No named remote execution hosts registered yet. Tasks run locally by default.
        </p>
      ) : (
        <ul className="space-y-2">
          {hosts.map((host) => (
            <li
              key={host.host_id}
              className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border px-3 py-2 text-xs"
            >
              <div className="space-y-0.5">
                <div className="flex items-center gap-2">
                  <span className="font-medium">{host.name}</span>
                  <Badge variant="outline">{KIND_LABEL[host.host_kind]}</Badge>
                  <Badge variant={STATUS_VARIANT[host.last_doctor_status]}>
                    doctor: {host.last_doctor_status}
                  </Badge>
                </div>
                <div className="text-muted-foreground">
                  {host.ssh_host || host.container_image || host.remote_workdir || "local"}
                </div>
              </div>
              <div className="flex items-center gap-1.5">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => void handleDoctor(host.name)}
                  disabled={doctorHost !== null}
                >
                  {doctorHost === host.name ? (
                    <Loader2 className="mr-1 h-3 w-3 animate-spin" />
                  ) : (
                    <Activity className="mr-1 h-3 w-3" />
                  )}
                  Doctor
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  aria-label={`Remove ${host.name}`}
                  onClick={() => void handleDelete(host.name)}
                >
                  <Trash2 className="h-3.5 w-3.5 text-muted-foreground" />
                </Button>
              </div>
            </li>
          ))}
        </ul>
      )}

      {doctorReport && (
        <div className="space-y-1.5 rounded-md border border-border bg-muted/20 p-3 text-xs">
          <div className="flex items-center justify-between">
            <span className="font-medium">
              Doctor Report: {doctorReport.host_name} ({doctorReport.duration_ms}ms)
            </span>
            <Badge variant={STATUS_VARIANT[doctorReport.status]}>{doctorReport.status}</Badge>
          </div>
          <ul className="space-y-1">
            {doctorReport.checks.map((chk) => (
              <li key={chk.check_id} className="flex flex-col gap-0.5">
                <div className="flex items-center gap-2">
                  <Badge variant={STATUS_VARIANT[chk.status]}>{chk.status}</Badge>
                  <span className="font-mono text-[11px]">{chk.check_id}</span>
                  <span className="text-muted-foreground">{chk.summary}</span>
                </div>
                {chk.fix_hint && (
                  <span className="pl-12 text-[11px] text-muted-foreground">Fix: {chk.fix_hint}</span>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}

      {reapReport && (
        <div className="rounded-md border border-border bg-muted/20 px-3 py-2 text-xs text-muted-foreground">
          Orphan {reapReport.dry_run ? "scan" : "reap"}: scanned={reapReport.scanned}, reaped={reapReport.reaped},
          failed={reapReport.failed}, escalated={reapReport.escalated}
        </div>
      )}
    </section>
  );
}
