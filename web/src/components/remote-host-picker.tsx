import { useCallback, useEffect, useState } from "react";
import {
  ExternalLink,
  Laptop,
  Loader2,
  PlugZap,
  RefreshCw,
  Server,
  ShieldAlert,
  Square,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { listExecutionHosts, type ExecutionHost, type ExecutionHostDoctorStatus } from "@/lib/api";
import {
  isRemoteWorktreeUnavailableError,
  listRemotePortForwards,
  startRemotePortForward,
  stopRemotePortForward,
  type RemotePortForwardEntry,
} from "@/lib/api-remote-worktree";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

const DOCTOR_BADGE_VARIANT: Record<
  ExecutionHostDoctorStatus,
  "outline" | "success" | "warning" | "destructive"
> = {
  unknown: "outline",
  pass: "success",
  warn: "warning",
  fail: "destructive",
};

export interface RemoteHostPickerProps {
  /** Empty string or null means Local Mac. */
  value: string;
  onChange: (hostName: string) => void;
  disabled?: boolean;
  /** When true, defers fetching execution_hosts until user expands remote host selection. */
  lazy?: boolean;
  className?: string;
}

/**
 * Clean Local Mac vs Remote Execution Host selector for Task/Worktree creation modals.
 * Loads `/api/v1/execution_hosts/list` on demand and degrades gracefully when unavailable.
 */
export function RemoteHostPicker({
  value,
  onChange,
  disabled = false,
  lazy = false,
  className,
}: RemoteHostPickerProps) {
  const { tx } = useWorkLocale();
  const [expanded, setExpanded] = useState(!lazy || Boolean(value));
  const [hosts, setHosts] = useState<ExecutionHost[]>([]);
  const [remoteEnabled, setRemoteEnabled] = useState(false);
  const [loading, setLoading] = useState(!lazy || Boolean(value));
  const [unavailable, setUnavailable] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const resp = await listExecutionHosts();
      setHosts((resp.hosts ?? []).filter((h) => h.host_kind !== "local"));
      setRemoteEnabled(Boolean(resp.remote_execution_enabled));
      setUnavailable(false);
    } catch {
      setHosts([]);
      setRemoteEnabled(false);
      setUnavailable(true);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!expanded) return;
    void load();
  }, [expanded, load]);

  return (
    <fieldset
      data-remote-host-picker=""
      disabled={disabled}
      className={cn("space-y-2 rounded-lg border border-border/80 bg-card/45 p-3", className)}
    >
      <div className="flex items-center justify-between gap-2">
        <legend className="text-xs font-medium text-foreground">
          {tx("执行主机", "Execution Host")}
        </legend>
        {!loading && !unavailable && (
          <Badge variant={remoteEnabled ? "success" : "outline"} className="text-[10px]">
            {remoteEnabled
              ? tx("远程执行已开启", "Remote ON")
              : tx("仅本机（远程未开启）", "Local Only")}
          </Badge>
        )}
      </div>

      <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
        <button
          type="button"
          data-host-option="local"
          aria-pressed={!value}
          onClick={() => onChange("")}
          className={cn(
            "flex items-center gap-2 rounded-lg border px-2.5 py-2 text-left text-xs transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
            !value
              ? "border-primary bg-primary/10 text-foreground"
              : "border-border/80 bg-background/70 text-muted-foreground hover:bg-accent/50 hover:text-foreground",
          )}
        >
          <Laptop className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
          <div className="min-w-0 flex-1">
            <div className="font-medium text-foreground">{tx("本机 Mac", "Local Mac")}</div>
            <div className="truncate text-[10px] text-muted-foreground">
              {tx("在本地工作区直接运行", "Run directly on local machine")}
            </div>
          </div>
        </button>

        {!expanded ? (
          <button
            type="button"
            data-expand-remote-hosts=""
            onClick={() => setExpanded(true)}
            className="flex items-center gap-2 rounded-lg border border-dashed border-border/80 bg-background/60 px-2.5 py-2 text-left text-xs text-muted-foreground transition-colors hover:border-primary/50 hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <Server className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
            <div className="min-w-0 flex-1">
              <div className="font-medium text-foreground">{tx("选择远程主机…", "Select Remote Host…")}</div>
              <div className="truncate text-[10px] text-muted-foreground">
                {tx("按需加载已登记的 Devbox", "Load registered execution_hosts")}
              </div>
            </div>
          </button>
        ) : loading ? (
          <div className="flex items-center gap-1.5 rounded-lg border border-border/60 bg-background/50 px-2.5 py-2 text-[11px] text-muted-foreground">
            <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
            <span>{tx("加载远程主机…", "Loading remote hosts…")}</span>
          </div>
        ) : null}

        {expanded && !loading && hosts.map((host) => {
          const active = value === host.name;
          const canSelect = remoteEnabled && host.enabled && host.last_doctor_status !== "fail";
          return (
            <button
              key={host.name}
              type="button"
              data-host-option={host.name}
              aria-pressed={active}
              disabled={!canSelect}
              onClick={() => onChange(host.name)}
              title={
                !remoteEnabled
                  ? tx("需先在 Settings 中开启 remote_execution.enabled", "Enable remote_execution.enabled in Settings first")
                  : host.ssh_host || host.name
              }
              className={cn(
                "flex items-center gap-2 rounded-lg border px-2.5 py-2 text-left text-xs transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-55",
                active
                  ? "border-primary bg-primary/10 text-foreground"
                  : "border-border/80 bg-background/70 text-muted-foreground hover:bg-accent/50 hover:text-foreground",
              )}
            >
              <Server className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-1.5">
                  <span className="truncate font-medium text-foreground">{host.name}</span>
                  <Badge variant={DOCTOR_BADGE_VARIANT[host.last_doctor_status] ?? "outline"} className="text-[9px]">
                    {host.last_doctor_status}
                  </Badge>
                </div>
                <div className="truncate font-mono text-[10px] text-muted-foreground">
                  {host.ssh_host || host.host_kind}
                </div>
              </div>
            </button>
          );
        })}
      </div>

      {expanded && !loading && !unavailable && hosts.length === 0 && (
        <p className="text-[11px] text-muted-foreground">
          {tx(
            "尚未登记远程 Devbox，可在 Settings 中添加 execution_hosts。",
            "No remote execution hosts registered yet. Add hosts in Settings.",
          )}
        </p>
      )}
    </fieldset>
  );
}

/* -------------------------------------------------------------------------- */
/* Remote Port-Forward Trigger for Embedded Browser Pane                      */
/* -------------------------------------------------------------------------- */

export interface RemotePortForwardPopoverProps {
  hostId: string;
  taskId?: string | null;
  worktreeKey?: string | null;
  onOpenLocalUrl: (localUrl: string) => void;
  className?: string;
}

export function RemotePortForwardPopover({
  hostId,
  taskId,
  worktreeKey,
  onOpenLocalUrl,
  className,
}: RemotePortForwardPopoverProps) {
  const { tx } = useWorkLocale();
  const [open, setOpen] = useState(false);
  const [portInput, setPortInput] = useState("3000");
  const [forwards, setForwards] = useState<RemotePortForwardEntry[]>([]);
  const [loading, setLoading] = useState(false);
  const [starting, setStarting] = useState(false);
  const [unavailable, setUnavailable] = useState(false);
  const [error, setError] = useState("");

  const refresh = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const list = await listRemotePortForwards({
        host_id: hostId,
        task_id: taskId ?? undefined,
        worktree_key: worktreeKey ?? undefined,
      });
      setForwards(list);
      setUnavailable(false);
    } catch (err) {
      if (isRemoteWorktreeUnavailableError(err)) {
        setUnavailable(true);
      } else {
        setError(errorText(err));
      }
    } finally {
      setLoading(false);
    }
  }, [hostId, taskId, worktreeKey]);

  useEffect(() => {
    if (open) {
      void refresh();
    }
  }, [open, refresh]);

  const handleStart = async () => {
    const port = Number.parseInt(portInput.trim(), 10);
    if (!Number.isInteger(port) || port < 1024 || port > 65535) {
      setError(tx("端口须在 1024–65535 之间。", "Port must be between 1024 and 65535."));
      return;
    }
    setStarting(true);
    setError("");
    try {
      const entry = await startRemotePortForward({
        host_id: hostId,
        remote_port: port,
        task_id: taskId ?? undefined,
        worktree_key: worktreeKey ?? undefined,
      });
      setForwards((prev) => [entry, ...prev.filter((f) => f.forward_id !== entry.forward_id)]);
      onOpenLocalUrl(entry.local_url);
      setOpen(false);
    } catch (err) {
      if (isRemoteWorktreeUnavailableError(err)) {
        setUnavailable(true);
      } else {
        setError(errorText(err));
      }
    } finally {
      setStarting(false);
    }
  };

  const handleStop = async (forwardId: string) => {
    setError("");
    try {
      await stopRemotePortForward({ forward_id: forwardId });
      setForwards((prev) => prev.filter((f) => f.forward_id !== forwardId));
    } catch (err) {
      setError(errorText(err));
    }
  };

  return (
    <div className={cn("relative inline-flex", className)}>
      <Button
        type="button"
        variant="outline"
        size="sm"
        data-remote-port-forward-trigger=""
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="h-7 gap-1 px-2 text-[11px]"
      >
        <PlugZap className="h-3 w-3 text-primary" aria-hidden="true" />
        <span>{tx("转发远程端口", "Forward Port")}</span>
      </Button>

      {open && (
        <div
          role="dialog"
          aria-label={tx("远程端口转发预览", "Remote port-forward preview")}
          data-remote-port-forward-popover=""
          className="absolute right-0 top-full z-40 mt-1.5 w-80 rounded-xl border border-border bg-popover p-3 text-xs text-popover-foreground shadow-lg"
        >
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 font-medium">
              <Server className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
              <span className="truncate">{hostId}</span>
            </div>
            <button
              type="button"
              onClick={() => void refresh()}
              aria-label={tx("刷新转发列表", "Refresh forwards")}
              className="rounded p-1 text-muted-foreground hover:bg-accent hover:text-foreground"
            >
              <RefreshCw className={cn("h-3 w-3", loading && "animate-spin")} />
            </button>
          </div>

          {unavailable ? (
            <div className="mt-2 flex items-start gap-1.5 rounded-md border border-border/80 bg-muted/40 p-2 text-[11px] text-muted-foreground">
              <ShieldAlert className="mt-0.5 h-3.5 w-3.5 shrink-0 text-warning" aria-hidden="true" />
              <span>
                {tx(
                  "远程端口转发未启用（需开启 remote_execution.enabled 与 remote_execution.worktree_preview.enabled）。",
                  "Remote port forwarding is disabled (requires remote_execution.enabled and remote_execution.worktree_preview.enabled).",
                )}
              </span>
            </div>
          ) : (
            <>
              <div className="mt-2.5 flex items-center gap-1.5">
                <Input
                  type="number"
                  min={1024}
                  max={65535}
                  value={portInput}
                  onChange={(e) => setPortInput(e.target.value)}
                  placeholder="3000"
                  aria-label={tx("远程端口", "Remote port")}
                  data-remote-port-input=""
                  className="h-7 font-mono text-xs"
                />
                <Button
                  type="button"
                  size="sm"
                  data-remote-port-start=""
                  disabled={starting}
                  onClick={() => void handleStart()}
                  className="h-7 shrink-0 px-2.5 text-[11px]"
                >
                  {starting ? <Loader2 className="h-3 w-3 animate-spin" /> : tx("转发并预览", "Forward & Open")}
                </Button>
              </div>
              <p className="mt-1 text-[10px] text-muted-foreground">
                {tx("仅绑定本机 127.0.0.1 回环地址，随任务结束自动回收。", "Bound to 127.0.0.1 loopback only; auto-cleaned when task ends.")}
              </p>

              {error && (
                <p role="alert" className="mt-1.5 text-[11px] text-destructive">{error}</p>
              )}

              {forwards.length > 0 && (
                <div className="mt-2.5 space-y-1.5 border-t border-border/70 pt-2">
                  <div className="text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">
                    {tx("活跃转发", "Active Forwards")}
                  </div>
                  {forwards.map((fw) => (
                    <div
                      key={fw.forward_id}
                      className="flex items-center justify-between gap-1.5 rounded-md border border-border/70 bg-background/80 px-2 py-1"
                    >
                      <div className="min-w-0 flex-1 font-mono text-[10px]">
                        <div className="truncate font-medium text-foreground">{fw.local_url}</div>
                        <div className="text-muted-foreground">:{fw.remote_port}</div>
                      </div>
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        onClick={() => {
                          onOpenLocalUrl(fw.local_url);
                          setOpen(false);
                        }}
                        aria-label={tx("在浏览器打开", "Open in browser")}
                        className="h-6 w-6 p-0"
                      >
                        <ExternalLink className="h-3 w-3" />
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        onClick={() => void handleStop(fw.forward_id)}
                        aria-label={tx("停止转发", "Stop forward")}
                        className="h-6 w-6 p-0 text-destructive hover:text-destructive"
                      >
                        <Square className="h-3 w-3" />
                      </Button>
                    </div>
                  ))}
                </div>
              )}
            </>
          )}
        </div>
      )}
    </div>
  );
}
