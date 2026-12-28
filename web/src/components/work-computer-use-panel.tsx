import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Camera,
  CheckCircle2,
  Clock,
  ExternalLink,
  Monitor,
  OctagonX,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import type {
  BrowserActionView,
  BrowserSessionView,
  DesktopServiceBridge,
  DesktopServiceStatus,
  PendingBrowserActionConfirmation,
} from "@/components/browser-settings";
import type {
  DesktopPendingListResponse,
  PendingDesktopConfirmation,
  PendingDesktopGrant,
} from "@/components/desktop-approval-banner";
import {
  DesktopDoctorChecklist,
  type DesktopDoctorBridge,
  type DesktopDoctorReportView,
} from "@/components/desktop-doctor-checklist";
import { useWorkLocale } from "@/lib/i18n";
import { startPolling } from "@/lib/polling";
import { realtimeHub } from "@/lib/realtime-hub";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";
import { callV1, V1Error } from "@/lib/v1";

function getDesktopServiceBridge(): (DesktopServiceBridge & DesktopDoctorBridge) | null {
  const desktop = (window as unknown as { looperDesktop?: { desktopService?: DesktopServiceBridge & DesktopDoctorBridge } }).looperDesktop;
  return desktop?.desktopService ?? null;
}

function isRenderableImageSrc(raw: string): boolean {
  const trimmed = raw.trim();
  return (
    trimmed.startsWith("data:image/") ||
    trimmed.startsWith("http://") ||
    trimmed.startsWith("https://") ||
    trimmed.startsWith("/") ||
    trimmed.startsWith("blob:")
  );
}

function formatTargetSummary(target: Record<string, unknown> | null | undefined): string {
  if (!target || typeof target !== "object") return "";
  const parts: string[] = [];
  for (const key of ["bundle_id", "role", "ref", "selector", "text", "name"]) {
    const val = target[key];
    if (typeof val === "string" && val.trim()) {
      parts.push(key === "ref" ? `[${val.trim()}]` : val.trim());
    }
  }
  return parts.join(" · ");
}

function screenshotLabel(raw: string, index: number): string {
  if (raw.startsWith("data:image/")) return `#${index + 1}`;
  const segments = raw.split("/").filter(Boolean);
  return segments[segments.length - 1] || `#${index + 1}`;
}

export interface WorkComputerUsePanelProps {
  taskId?: string;
  pollIntervalMs?: number;
}

/**
 * Live Computer Use Inspector tab mounted lazily inside `#work` split pane.
 * NEVER fetches `/api/v1/browser/*` until mounted by selecting the `Computer Use` tab.
 * Gracefully degrades on 403/404 when managed browser / desktop capability is disabled.
 */
export function WorkComputerUsePanel({
  taskId,
  pollIntervalMs = 5000,
}: WorkComputerUsePanelProps) {
  const { tx } = useWorkLocale();
  const desktopServiceBridge = getDesktopServiceBridge();

  const [capabilityDisabled, setCapabilityDisabled] = useState(false);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState("");

  const [sessions, setSessions] = useState<BrowserSessionView[]>([]);
  const [selectedSessionId, setSelectedSessionId] = useState<number | null>(null);
  const [actions, setActions] = useState<BrowserActionView[]>([]);
  const [actionsLoading, setActionsLoading] = useState(false);

  const [browserConfirmations, setBrowserConfirmations] = useState<PendingBrowserActionConfirmation[]>([]);
  const [desktopGrants, setDesktopGrants] = useState<PendingDesktopGrant[]>([]);
  const [desktopConfirmations, setDesktopConfirmations] = useState<PendingDesktopConfirmation[]>([]);
  const [decisionBusyId, setDecisionBusyId] = useState<string | null>(null);

  const [daemonStatus, setDaemonStatus] = useState<DesktopServiceStatus | null>(null);
  const [doctorReport, setDoctorReport] = useState<DesktopDoctorReportView | null>(null);
  const [doctorRefreshSignal, setDoctorRefreshSignal] = useState(0);
  const [daemonBusy, setDaemonBusy] = useState(false);
  const [daemonNotice, setDaemonNotice] = useState("");
  const [daemonError, setDaemonError] = useState("");

  const [previewScreenshot, setPreviewScreenshot] = useState<{
    src: string;
    label: string;
    tool: string;
    seq: number;
  } | null>(null);
  const [previewImgBroken, setPreviewImgBroken] = useState(false);

  const refreshDaemonStatus = useCallback(async () => {
    if (!desktopServiceBridge) return;
    setDaemonError("");
    try {
      const status = await desktopServiceBridge.status();
      setDaemonStatus(status);
      if (status.error) {
        setDaemonError(status.error);
      }
    } catch (err) {
      setDaemonError(errorText(err));
    }
  }, [desktopServiceBridge]);

  const loadActionsForSession = useCallback(
    async (sessionId: number, signal?: AbortSignal) => {
      setActionsLoading(true);
      try {
        const res = await callV1<{ actions: BrowserActionView[] }>(
          "/api/v1/browser/actions_list",
          { session_id: sessionId, limit: 100 },
          signal ? { signal } : undefined,
        );
        if (signal?.aborted) return;
        if (!("status" in res)) {
          setActions(Array.isArray(res.actions) ? res.actions : []);
        }
      } catch (err) {
        if (signal?.aborted) return;
        if (err instanceof V1Error && (err.status === 403 || err.status === 404)) {
          setActions([]);
          return;
        }
        setError(errorText(err));
      } finally {
        if (!signal?.aborted) {
          setActionsLoading(false);
        }
      }
    },
    [],
  );

  const fetchSnapshot = useCallback(
    async (signal?: AbortSignal): Promise<boolean> => {
      setError("");
      try {
        const sessionReq: Record<string, unknown> = { limit: 20 };
        if (taskId) {
          sessionReq.task_id = taskId;
        }
        const sessionsRes = await callV1<{ sessions: BrowserSessionView[] }>(
          "/api/v1/browser/sessions_list",
          sessionReq,
          signal ? { signal } : undefined,
        );
        if (signal?.aborted) return true;
        if ("status" in sessionsRes) {
          setLoading(false);
          return true;
        }

        const nextSessions = Array.isArray(sessionsRes.sessions) ? sessionsRes.sessions : [];
        setCapabilityDisabled(false);
        setSessions(nextSessions);
        setSelectedSessionId((prev) => {
          if (prev !== null && nextSessions.some((s) => s.id === prev)) {
            return prev;
          }
          return nextSessions[0]?.id ?? null;
        });

        // Fetch pending Mode A/B browser confirmations (optional if unavailable).
        try {
          const confRes = await callV1<{ confirmations: PendingBrowserActionConfirmation[] }>(
            "/api/v1/browser/confirmations_list",
            {},
            signal ? { signal } : undefined,
          );
          if (!signal?.aborted && !("status" in confRes)) {
            setBrowserConfirmations(Array.isArray(confRes.confirmations) ? confRes.confirmations : []);
          }
        } catch (err) {
          if (!signal?.aborted) {
            if (err instanceof V1Error && (err.status === 403 || err.status === 404)) {
              setBrowserConfirmations([]);
            }
          }
        }

        // Fetch pending Mode C desktop grants & confirmations (403/404 when Mode C is off).
        try {
          const desktopRes = await callV1<DesktopPendingListResponse>(
            "/api/v1/browser/desktop_pending_list",
            {},
            signal ? { signal } : undefined,
          );
          if (!signal?.aborted && !("status" in desktopRes)) {
            setDesktopGrants(Array.isArray(desktopRes.grants) ? desktopRes.grants : []);
            setDesktopConfirmations(Array.isArray(desktopRes.confirmations) ? desktopRes.confirmations : []);
          }
        } catch (err) {
          if (!signal?.aborted) {
            if (err instanceof V1Error && (err.status === 403 || err.status === 404)) {
              setDesktopGrants([]);
              setDesktopConfirmations([]);
            }
          }
        }

        void refreshDaemonStatus();
        setLoading(false);
        return false;
      } catch (err) {
        if (signal?.aborted) return true;
        if (err instanceof V1Error && (err.status === 403 || err.status === 404)) {
          setCapabilityDisabled(true);
          setSessions([]);
          setActions([]);
          setBrowserConfirmations([]);
          setDesktopGrants([]);
          setDesktopConfirmations([]);
          setLoading(false);
          return true;
        }
        setError(errorText(err));
        setLoading(false);
        return false;
      }
    },
    [refreshDaemonStatus, taskId],
  );

  useEffect(() => {
    setLoading(true);
    setCapabilityDisabled(false);
    // Legitimate B site: live screenshot frame stream polls continuously,
    // augmented with immediate frame refresh on matching `task.activity` SSE events.
    const stopPoll = startPolling((signal) => fetchSnapshot(signal), pollIntervalMs);
    const unsubActivity = realtimeHub.subscribe(["task.activity"], (_topic, data) => {
      if (data.task_id && data.task_id !== taskId) return;
      void fetchSnapshot();
    });
    return () => {
      stopPoll();
      unsubActivity();
    };
  }, [fetchSnapshot, pollIntervalMs, taskId]);

  useEffect(() => {
    if (capabilityDisabled || selectedSessionId === null) {
      setActions([]);
      return;
    }
    const controller = new AbortController();
    void loadActionsForSession(selectedSessionId, controller.signal);
    return () => controller.abort();
  }, [capabilityDisabled, loadActionsForSession, selectedSessionId]);

  useEffect(() => {
    if (!previewScreenshot) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setPreviewScreenshot(null);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [previewScreenshot]);

  const handleManualRefresh = async () => {
    setRefreshing(true);
    try {
      setDoctorRefreshSignal((n) => n + 1);
      await fetchSnapshot();
      if (selectedSessionId !== null) {
        await loadActionsForSession(selectedSessionId);
      }
    } finally {
      setRefreshing(false);
    }
  };

  const handleEmergencyStop = async () => {
    if (!desktopServiceBridge) return;
    setDaemonBusy(true);
    setDaemonError("");
    setDaemonNotice("");
    try {
      const res = await desktopServiceBridge.stop();
      if (!res.ok && res.error) {
        setDaemonError(res.error);
      } else {
        setDaemonNotice(tx("已紧急停止本地桌面操控服务", "Desktop control service stopped."));
      }
      await refreshDaemonStatus();
      setDoctorRefreshSignal((n) => n + 1);
    } catch (err) {
      setDaemonError(errorText(err));
    } finally {
      setDaemonBusy(false);
    }
  };

  const decideBrowserConfirmation = async (
    item: PendingBrowserActionConfirmation,
    decision: "approve" | "decline",
  ) => {
    setDecisionBusyId(item.confirmation_id);
    setError("");
    try {
      await callV1("/api/v1/browser/confirm", {
        confirmation_id: item.confirmation_id,
        decision,
        expected_args_digest: item.args_digest,
      });
      setBrowserConfirmations((prev) => prev.filter((row) => row.confirmation_id !== item.confirmation_id));
      await fetchSnapshot();
      if (selectedSessionId !== null) {
        await loadActionsForSession(selectedSessionId);
      }
    } catch (err) {
      setError(errorText(err));
    } finally {
      setDecisionBusyId(null);
    }
  };

  const decideDesktopGrant = async (item: PendingDesktopGrant, decision: "approve" | "reject") => {
    setDecisionBusyId(item.grant_request_id);
    setError("");
    try {
      await callV1("/api/v1/browser/desktop_grant_decide", {
        grant_request_id: item.grant_request_id,
        decision,
      });
      setDesktopGrants((prev) => prev.filter((row) => row.grant_request_id !== item.grant_request_id));
      await fetchSnapshot();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setDecisionBusyId(null);
    }
  };

  const decideDesktopConfirmation = async (item: PendingDesktopConfirmation, decision: "approve" | "reject") => {
    setDecisionBusyId(item.confirmation_id);
    setError("");
    try {
      await callV1("/api/v1/browser/desktop_confirm", {
        confirmation_id: item.confirmation_id,
        decision,
        expected_binding_hash: item.binding_hash,
      });
      setDesktopConfirmations((prev) => prev.filter((row) => row.confirmation_id !== item.confirmation_id));
      await fetchSnapshot();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setDecisionBusyId(null);
    }
  };

  const openSessionCount = useMemo(
    () => sessions.filter((session) => session.state === "open").length,
    [sessions],
  );
  const selectedSession = useMemo(
    () => sessions.find((session) => session.id === selectedSessionId) ?? null,
    [selectedSessionId, sessions],
  );
  const totalPending = browserConfirmations.length + desktopGrants.length + desktopConfirmations.length;

  const scopeLabel = (scope: string) => {
    if (scope === "control") return tx("控制 (当前轮次)", "Control (turn)");
    if (scope === "read") return tx("只读 (当前会话)", "Read-only (session)");
    return scope;
  };

  if (capabilityDisabled) {
    return (
      <div
        data-work-computer-use-panel=""
        data-computer-use-state="disabled"
        className="flex min-h-0 flex-1 flex-col items-center justify-center p-6 text-center"
      >
        <div className="max-w-md space-y-3 rounded-lg border border-border bg-card p-5 shadow-sm">
          <div className="mx-auto flex h-10 w-10 items-center justify-center rounded-full bg-muted">
            <Monitor className="h-5 w-5 text-muted-foreground" aria-hidden="true" />
          </div>
          <h3 className="text-sm font-semibold">
            {tx("受控浏览器与桌面操控尚未开启", "Managed Browser & Desktop Control Disabled")}
          </h3>
          <p className="text-xs leading-relaxed text-muted-foreground">
            {tx(
              "开启 Mode A 受控浏览器或 Mode C macOS 原生桌面操控后，可在此实时查看操作时间线、审计截图并一键审批高危写入或桌面点击。",
              "Enable Mode A Managed Browser or Mode C macOS Desktop Control to inspect live action timelines, audit screenshots, and approve browser or desktop actions inline.",
            )}
          </p>
          <div className="pt-1">
            <a
              href="#settings/browser"
              className="inline-flex h-8 items-center justify-center gap-1.5 rounded-md bg-primary px-3 text-xs font-medium text-primary-foreground transition-colors hover:bg-primary/90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <span>{tx("前往开启受控浏览器与桌面操控", "Enable Managed Browser & Desktop Control")}</span>
              <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
            </a>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div
      data-work-computer-use-panel=""
      data-computer-use-state="ready"
      className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-background text-sm"
    >
      {/* 1. Status & Emergency Stop Bar */}
      <div className="shrink-0 space-y-2 border-b border-border bg-muted/20 px-3 py-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-1.5">
            <Monitor className="h-4 w-4 shrink-0 text-primary" aria-hidden="true" />
            <span className="text-xs font-semibold">
              {tx("画面实况 · Computer Use", "Computer Use Live Inspector")}
            </span>
            <Badge variant={openSessionCount > 0 ? "default" : "outline"}>
              {tx(
                `Mode A/B 会话 ${openSessionCount > 0 ? `${openSessionCount} 进行中` : `${sessions.length} 条记录`}`,
                `Mode A/B ${openSessionCount > 0 ? `${openSessionCount} open` : `${sessions.length} sessions`}`,
              )}
            </Badge>
            {desktopServiceBridge ? (
              <Badge variant={daemonStatus?.running ? "default" : "outline"} data-desktop-service-badge="">
                {daemonStatus?.running
                  ? tx("Mode C 运行中", "Mode C Running")
                  : tx("Mode C 未启动", "Mode C Stopped")}
              </Badge>
            ) : (
              <Badge variant="outline">
                {tx("Mode C 需桌面端", "Mode C Desktop App")}
              </Badge>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-1.5">
            {desktopServiceBridge && daemonStatus?.running && (
              <Button
                type="button"
                size="sm"
                variant="destructive"
                className="h-7 gap-1 px-2.5 text-xs"
                disabled={daemonBusy}
                onClick={() => void handleEmergencyStop()}
              >
                <OctagonX className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{tx("紧急停止桌面操控", "Stop Desktop Control")}</span>
              </Button>
            )}
            <Button
              type="button"
              size="sm"
              variant="outline"
              className="h-7 gap-1 px-2 text-xs"
              disabled={refreshing}
              onClick={() => void handleManualRefresh()}
              aria-label={tx("刷新实况", "Refresh live inspector")}
            >
              <RefreshCw className={cn("h-3 w-3", refreshing && "animate-spin")} aria-hidden="true" />
              <span>{tx("刷新", "Refresh")}</span>
            </Button>
            <a
              href="#settings/browser"
              className="inline-flex h-7 items-center gap-1 rounded-md border border-border px-2 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
            >
              <span>{tx("设置", "Settings")}</span>
            </a>
          </div>
        </div>

        {/* 7-point Mode C Doctor Checklist (falls back to static trust pills if doctor bridge/API is unavailable) */}
        <DesktopDoctorChecklist
          bridge={desktopServiceBridge}
          refreshSignal={doctorRefreshSignal}
          onReportLoaded={setDoctorReport}
          onServiceMutated={() => void refreshDaemonStatus()}
        />

        {/* Fallback macOS Trust Pills when doctor report is not available */}
        {!doctorReport && daemonStatus && (
          <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
            <span className="text-muted-foreground">{tx("macOS 信任状态：", "macOS Trust:")}</span>
            <Badge
              variant={daemonStatus.accessibilityTrusted ? "default" : "outline"}
              className={cn(
                "gap-1 text-[11px]",
                daemonStatus.accessibilityTrusted === false && "border-warning/60 text-warning",
              )}
            >
              {daemonStatus.accessibilityTrusted ? (
                <ShieldCheck className="h-3 w-3" aria-hidden="true" />
              ) : (
                <ShieldAlert className="h-3 w-3" aria-hidden="true" />
              )}
              <span>
                {tx("辅助功能 Accessibility", "Accessibility")}:{" "}
                {daemonStatus.accessibilityTrusted === true
                  ? tx("已授权", "Trusted")
                  : daemonStatus.accessibilityTrusted === false
                    ? tx("未授权", "Missing")
                    : tx("未知", "Unknown")}
              </span>
            </Badge>
            <Badge
              variant={daemonStatus.screenRecordingTrusted ? "default" : "outline"}
              className={cn(
                "gap-1 text-[11px]",
                daemonStatus.screenRecordingTrusted === false && "border-warning/60 text-warning",
              )}
            >
              {daemonStatus.screenRecordingTrusted ? (
                <ShieldCheck className="h-3 w-3" aria-hidden="true" />
              ) : (
                <ShieldAlert className="h-3 w-3" aria-hidden="true" />
              )}
              <span>
                {tx("屏幕录制 Screen Recording", "Screen Recording")}:{" "}
                {daemonStatus.screenRecordingTrusted === true
                  ? tx("已授权", "Trusted")
                  : daemonStatus.screenRecordingTrusted === false
                    ? tx("未授权", "Missing")
                    : tx("未知", "Unknown")}
              </span>
            </Badge>
          </div>
        )}

        {daemonNotice && (
          <div
            role="status"
            data-dismissible-notice="daemon"
            className="flex items-start justify-between gap-2 rounded-md border border-success/40 bg-success/10 px-2.5 py-1.5 text-xs text-success"
          >
            <span className="min-w-0 break-words">{daemonNotice}</span>
            <button
              type="button"
              aria-label={tx("关闭提示", "Dismiss")}
              onClick={() => setDaemonNotice("")}
              className="shrink-0 rounded p-0.5 text-current opacity-80 transition-opacity hover:opacity-100 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        )}
        {daemonError && (
          <div
            role="alert"
            data-dismissible-error="daemon"
            className="flex items-start justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/10 px-2.5 py-1.5 text-xs text-destructive"
          >
            <span className="min-w-0 break-words">{daemonError}</span>
            <button
              type="button"
              aria-label={tx("关闭提示", "Dismiss")}
              onClick={() => setDaemonError("")}
              className="shrink-0 rounded p-0.5 text-current opacity-80 transition-opacity hover:opacity-100 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        )}
        {error && (
          <div
            role="alert"
            data-dismissible-error="api"
            className="flex items-start justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/10 px-2.5 py-1.5 text-xs text-destructive"
          >
            <span className="min-w-0 break-words">{error}</span>
            <button
              type="button"
              aria-label={tx("关闭提示", "Dismiss")}
              onClick={() => setError("")}
              className="shrink-0 rounded p-0.5 text-current opacity-80 transition-opacity hover:opacity-100 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        )}
      </div>

      {/* Main Scrollable Content */}
      <div className="min-h-0 flex-1 space-y-4 overflow-y-auto p-3">
        {loading && (
          <p role="status" className="py-4 text-center text-xs text-muted-foreground">
            {tx("正在加载受控浏览器与桌面操控实况…", "Loading Computer Use sessions and approvals…")}
          </p>
        )}

        {/* 2. Inline Pending Approvals */}
        {totalPending > 0 && (
          <section
            aria-label={tx("待审批操控请求", "Pending Computer Use Approvals")}
            className="space-y-2 rounded-lg border border-warning/40 bg-warning/5 p-3"
          >
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-1.5">
                <ShieldAlert className="h-4 w-4 text-warning" aria-hidden="true" />
                <h4 className="text-xs font-semibold">
                  {tx(`待审批操控请求 (${totalPending})`, `Pending Approvals (${totalPending})`)}
                </h4>
              </div>
            </div>

            <div className="space-y-2">
              {browserConfirmations.map((item) => (
                <div
                  key={item.confirmation_id}
                  data-pending-browser-confirm={item.confirmation_id}
                  className="space-y-1.5 rounded-md border border-border bg-background p-2.5"
                >
                  <div className="flex flex-wrap items-center gap-1.5">
                    <Badge variant="outline">{tx("浏览器写入", "Browser Write")}</Badge>
                    <Badge variant="outline" className="font-mono text-[11px]">{item.tool}</Badge>
                    <Badge variant="outline">{item.effect}</Badge>
                  </div>
                  {item.url && (
                    <p className="truncate font-mono text-[11px] text-muted-foreground" title={item.url}>
                      {item.url}
                    </p>
                  )}
                  {item.summary && <p className="break-words text-xs">{item.summary}</p>}
                  <div className="flex flex-wrap items-center gap-1.5 pt-1">
                    <Button
                      type="button"
                      size="sm"
                      className="h-7 px-2.5 text-xs"
                      disabled={decisionBusyId !== null}
                      onClick={() => void decideBrowserConfirmation(item, "approve")}
                    >
                      {tx("批准", "Approve")}
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      className="h-7 px-2.5 text-xs"
                      disabled={decisionBusyId !== null}
                      onClick={() => void decideBrowserConfirmation(item, "decline")}
                    >
                      {tx("拒绝", "Decline")}
                    </Button>
                  </div>
                </div>
              ))}

              {desktopGrants.map((item) => (
                <div
                  key={item.grant_request_id}
                  data-pending-desktop-grant={item.grant_request_id}
                  className="space-y-1.5 rounded-md border border-border bg-background p-2.5"
                >
                  <div className="flex flex-wrap items-center gap-1.5">
                    <Badge variant="outline">{tx("macOS 应用授权", "macOS App Grant")}</Badge>
                    <span className="font-mono text-xs font-medium">{item.bundle_id}</span>
                    <Badge variant="outline">{scopeLabel(item.scope)}</Badge>
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5 pt-1">
                    <Button
                      type="button"
                      size="sm"
                      className="h-7 px-2.5 text-xs"
                      disabled={decisionBusyId !== null}
                      onClick={() => void decideDesktopGrant(item, "approve")}
                    >
                      {tx("批准", "Approve")}
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      className="h-7 px-2.5 text-xs"
                      disabled={decisionBusyId !== null}
                      onClick={() => void decideDesktopGrant(item, "reject")}
                    >
                      {tx("拒绝", "Reject")}
                    </Button>
                  </div>
                </div>
              ))}

              {desktopConfirmations.map((item) => (
                <div
                  key={item.confirmation_id}
                  data-pending-desktop-confirm={item.confirmation_id}
                  className="space-y-1.5 rounded-md border border-border bg-background p-2.5"
                >
                  <div className="flex flex-wrap items-center gap-1.5">
                    <Badge variant="outline">{tx("桌面操作确认", "Desktop Action")}</Badge>
                    <span className="font-mono text-xs font-medium">{item.bundle_id}</span>
                    <Badge variant="outline">{item.effect}</Badge>
                    {item.role && <span className="font-mono text-[11px] text-muted-foreground">{item.role}</span>}
                    {item.ref && <span className="font-mono text-[11px] text-muted-foreground">[{item.ref}]</span>}
                    {item.is_secure && (
                      <Badge variant="destructive">{tx("敏感输入", "Sensitive input")}</Badge>
                    )}
                    {item.requires_foreground && (
                      <Badge variant="outline">{tx("需切前台", "Foreground required")}</Badge>
                    )}
                  </div>
                  {item.model_stated_purpose && (
                    <p className="break-words text-xs text-muted-foreground">{item.model_stated_purpose}</p>
                  )}
                  <div className="flex flex-wrap items-center gap-1.5 pt-1">
                    <Button
                      type="button"
                      size="sm"
                      className="h-7 px-2.5 text-xs"
                      disabled={decisionBusyId !== null}
                      onClick={() => void decideDesktopConfirmation(item, "approve")}
                    >
                      {tx("批准", "Approve")}
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      className="h-7 px-2.5 text-xs"
                      disabled={decisionBusyId !== null}
                      onClick={() => void decideDesktopConfirmation(item, "reject")}
                    >
                      {tx("拒绝", "Reject")}
                    </Button>
                  </div>
                </div>
              ))}
            </div>
          </section>
        )}

        {/* 3. Sessions & Audited Action Timeline */}
        {!loading && sessions.length === 0 ? (
          <div className="rounded-lg border border-dashed border-border p-6 text-center">
            <CheckCircle2 className="mx-auto mb-2 h-6 w-6 text-muted-foreground/70" aria-hidden="true" />
            <p className="text-xs font-medium">
              {tx("暂无受控浏览器或桌面操控会话记录", "No Computer Use sessions recorded yet")}
            </p>
            <p className="mt-1 text-xs text-muted-foreground">
              {tx(
                "当 Agent 调用受控浏览器或 macOS 桌面操控工具时，会话与每步审计动作会实时出现在这里。",
                "Sessions and audited tool actions will appear here as soon as an agent uses browser or desktop tools.",
              )}
            </p>
          </div>
        ) : (
          <div className="space-y-3">
            {/* Session picker */}
            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <h4 className="text-xs font-semibold text-muted-foreground">
                  {tx(`操控会话 (${sessions.length})`, `Sessions (${sessions.length})`)}
                </h4>
              </div>
              <div className="flex flex-wrap gap-1.5" role="listbox" aria-label={tx("操控会话列表", "Computer Use sessions")}>
                {sessions.map((session) => {
                  const active = session.id === selectedSessionId;
                  return (
                    <button
                      key={session.id}
                      type="button"
                      role="option"
                      aria-selected={active}
                      onClick={() => setSelectedSessionId(session.id)}
                      className={cn(
                        "inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1 text-xs transition-colors",
                        active
                          ? "border-primary bg-primary/10 text-primary"
                          : "border-border bg-card text-muted-foreground hover:text-foreground",
                      )}
                    >
                      <span className="font-mono font-medium">#{session.id}</span>
                      <span>{session.mode}</span>
                      <Badge variant={session.state === "open" ? "default" : "outline"} className="h-4 px-1 text-[10px]">
                        {session.state}
                      </Badge>
                      <span className="text-[11px] opacity-80">
                        {tx(`${session.actions} 步`, `${session.actions} acts`)}
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>

            {/* Selected session action timeline */}
            {selectedSession && (
              <section
                aria-label={tx("审计操作时间线", "Audited Action Timeline")}
                className="space-y-2 rounded-lg border border-border bg-card p-3"
              >
                <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/60 pb-2">
                  <div className="flex flex-wrap items-center gap-1.5 text-xs">
                    <span className="font-semibold">
                      {tx(`会话 #${selectedSession.id} 操作时间线`, `Session #${selectedSession.id} Timeline`)}
                    </span>
                    <Badge variant="outline">{selectedSession.initiator}</Badge>
                    <span className="text-muted-foreground">
                      {tx(
                        `${selectedSession.actions} 动作 · ${selectedSession.screenshots} 截图`,
                        `${selectedSession.actions} actions · ${selectedSession.screenshots} screenshots`,
                      )}
                    </span>
                  </div>
                </div>

                {actionsLoading && actions.length === 0 ? (
                  <p role="status" className="py-2 text-xs text-muted-foreground">
                    {tx("正在加载操作记录…", "Loading actions…")}
                  </p>
                ) : actions.length === 0 ? (
                  <p className="py-2 text-xs text-muted-foreground">
                    {tx("该会话暂无操作记录。", "No audited actions recorded for this session.")}
                  </p>
                ) : (
                  <ol className="space-y-2" data-action-timeline="">
                    {actions.map((action) => {
                      const targetSummary = formatTargetSummary(action.target);
                      const denied = action.decision === "deny" || action.decision === "declined" || action.decision === "rejected";
                      return (
                        <li
                          key={action.id}
                          data-action-seq={action.seq}
                          className="space-y-1.5 rounded-md border border-border/70 bg-background/70 p-2.5 text-xs"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-1.5">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <span className="font-mono text-[11px] text-muted-foreground">#{action.seq}</span>
                              <span className="font-mono font-semibold">{action.tool}</span>
                              <Badge variant="outline" className="text-[10px]">{action.effect}</Badge>
                              <Badge
                                variant={denied ? "destructive" : "outline"}
                                className="text-[10px]"
                              >
                                {action.decision}
                              </Badge>
                              <span className="text-[11px] text-muted-foreground">{action.result}</span>
                            </div>
                            {typeof action.duration_ms === "number" && (
                              <span className="inline-flex items-center gap-1 font-mono text-[11px] text-muted-foreground">
                                <Clock className="h-3 w-3" aria-hidden="true" />
                                {action.duration_ms} ms
                              </span>
                            )}
                          </div>

                          {(action.url || targetSummary) && (
                            <p className="truncate font-mono text-[11px] text-muted-foreground" title={action.url || targetSummary}>
                              {action.url || targetSummary}
                            </p>
                          )}

                          {Array.isArray(action.screenshots) && action.screenshots.length > 0 && (
                            <div className="flex flex-wrap items-center gap-2 pt-1">
                              {action.screenshots.map((shot, idx) => {
                                const label = screenshotLabel(shot, idx);
                                const renderable = isRenderableImageSrc(shot);
                                return (
                                  <button
                                    key={`${action.id}-shot-${idx}`}
                                    type="button"
                                    data-screenshot-thumb=""
                                    onClick={() => {
                                      setPreviewImgBroken(false);
                                      setPreviewScreenshot({
                                        src: shot,
                                        label,
                                        tool: action.tool,
                                        seq: action.seq,
                                      });
                                    }}
                                    className="group inline-flex items-center gap-1.5 rounded border border-border bg-muted/40 p-1 text-[11px] text-foreground transition-colors hover:border-primary/60 hover:bg-accent"
                                    title={tx(`查看截图 ${label}`, `View screenshot ${label}`)}
                                  >
                                    {renderable ? (
                                      <img
                                        src={shot}
                                        alt={`${action.tool} ${label}`}
                                        className="h-8 w-12 rounded-sm object-cover"
                                      />
                                    ) : (
                                      <Camera className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
                                    )}
                                    <span className="max-w-[140px] truncate font-mono">{label}</span>
                                  </button>
                                );
                              })}
                            </div>
                          )}
                        </li>
                      );
                    })}
                  </ol>
                )}
              </section>
            )}
          </div>
        )}
      </div>

      {/* Screenshot Preview Modal */}
      {previewScreenshot && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label={tx("审计截图预览", "Audit screenshot preview")}
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4"
          onClick={() => setPreviewScreenshot(null)}
        >
          <div
            className="max-h-[90vh] w-full max-w-3xl overflow-hidden rounded-lg border border-border bg-background shadow-xl"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="flex items-center justify-between gap-2 border-b border-border px-4 py-2.5">
              <div className="min-w-0">
                <div className="truncate font-mono text-xs font-semibold">
                  #{previewScreenshot.seq} · {previewScreenshot.tool} · {previewScreenshot.label}
                </div>
                <div className="truncate font-mono text-[11px] text-muted-foreground">
                  {previewScreenshot.src}
                </div>
              </div>
              <Button
                type="button"
                size="sm"
                variant="ghost"
                aria-label={tx("关闭截图预览", "Close screenshot preview")}
                onClick={() => setPreviewScreenshot(null)}
              >
                <X className="h-4 w-4" aria-hidden="true" />
              </Button>
            </div>
            <div className="flex max-h-[75vh] items-center justify-center overflow-auto bg-muted/20 p-4">
              {isRenderableImageSrc(previewScreenshot.src) && !previewImgBroken ? (
                <img
                  src={previewScreenshot.src}
                  alt={`${previewScreenshot.tool} screenshot`}
                  className="max-h-[70vh] max-w-full rounded border border-border object-contain"
                  onError={() => setPreviewImgBroken(true)}
                />
              ) : (
                <div className="space-y-2 py-8 text-center text-xs text-muted-foreground">
                  <Camera className="mx-auto h-8 w-8 opacity-60" aria-hidden="true" />
                  <p>{tx("截图审计路径：", "Audit screenshot path:")}</p>
                  <p className="break-all font-mono text-foreground">{previewScreenshot.src}</p>
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
