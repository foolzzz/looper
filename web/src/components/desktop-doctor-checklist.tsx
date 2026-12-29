import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Copy,
  ExternalLink,
  RefreshCw,
  RotateCw,
  ShieldAlert,
  ShieldCheck,
  Unlock,
  Wrench,
  X,
  XCircle,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";
import { callV1, V1Error } from "@/lib/v1";

export type DesktopSystemSettingsPane = "accessibility" | "screen_recording";

export interface DesktopDoctorCheckItem {
  id: string;
  status: string;
  ok: boolean;
  detail: string;
  remediation?: string | null;
  latencyMs?: number;
  latency_ms?: number | null;
  state?: string | null;
  holderSessionId?: string | null;
  holder_session_id?: string | null;
  trusted?: boolean | null;
  identifier?: string | null;
  authority?: string | null;
  running?: boolean | null;
  pid?: number | null;
}

export interface DesktopDoctorReportView {
  ok: boolean;
  label?: string;
  platform?: string;
  checks: DesktopDoctorCheckItem[];
  remediation: string[];
  error?: string;
}

export interface DesktopDoctorBridge {
  status?: () => Promise<{ running: boolean; error?: string }>;
  stop?: () => Promise<{ ok: boolean; running?: boolean; error?: string }>;
  doctor?: () => Promise<DesktopDoctorReportView>;
  installAgent?: () => Promise<{ ok: boolean; installed?: boolean; loaded?: boolean; error?: string }>;
  restart?: () => Promise<{ ok: boolean; restarted?: boolean; ready?: boolean; error?: string }>;
  requestPermissions?: () => Promise<{
    ok: boolean;
    prompted?: boolean;
    accessibilityTrusted?: boolean;
    screenRecordingTrusted?: boolean;
    error?: string;
  }>;
  openSystemSettings?: (pane: DesktopSystemSettingsPane) => Promise<{ ok: boolean; error?: string }>;
}

export interface DesktopDoctorChecklistProps {
  bridge?: DesktopDoctorBridge | null;
  refreshSignal?: number;
  onReportLoaded?: (report: DesktopDoctorReportView | null) => void;
  onServiceMutated?: () => void;
}

const CHECK_LABELS: Record<string, { zh: string; en: string }> = {
  launch_agent_plist: { zh: "LaunchAgent 配置", en: "LaunchAgent Plist" },
  launchctl_service: { zh: "后台守护进程", en: "Aqua Daemon" },
  socket_ipc: { zh: "本地 Socket 通信", en: "Local Socket IPC" },
  helper_signature: { zh: "Helper 代码签名", en: "Helper Code Signature" },
  accessibility_permission: { zh: "辅助功能权限", en: "Accessibility (AX)" },
  screen_recording_permission: { zh: "屏幕录制权限", en: "Screen Recording" },
  machine_lease: { zh: "机器独占租约", en: "Machine Lease" },
};

function normalizeCheck(raw: DesktopDoctorCheckItem): DesktopDoctorCheckItem {
  return {
    ...raw,
    latencyMs: typeof raw.latencyMs === "number" ? raw.latencyMs : typeof raw.latency_ms === "number" ? raw.latency_ms : undefined,
    holderSessionId: raw.holderSessionId ?? raw.holder_session_id ?? null,
  };
}

function getBridgeFromWindow(): DesktopDoctorBridge | null {
  const desktop = (window as unknown as { looperDesktop?: { desktopService?: DesktopDoctorBridge } }).looperDesktop;
  return desktop?.desktopService ?? null;
}

async function copyCommandText(cmd: string): Promise<boolean> {
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      await navigator.clipboard.writeText(cmd);
      return true;
    }
  } catch {
    // Fall through.
  }
  return false;
}

/**
 * 7-point Mode C `looper desktop doctor` visual checklist with one-click macOS
 * System Settings deep links, focus-return auto-recheck, and zero-noise collapse
 * when all 7 checks pass.
 */
export function DesktopDoctorChecklist({
  bridge: bridgeProp,
  refreshSignal = 0,
  onReportLoaded,
  onServiceMutated,
}: DesktopDoctorChecklistProps) {
  const { tx } = useWorkLocale();
  const bridge = bridgeProp !== undefined ? bridgeProp : getBridgeFromWindow();
  const hasDesktopDoctor = typeof bridge?.doctor === "function";

  const [report, setReport] = useState<DesktopDoctorReportView | null>(null);
  const [unavailable, setUnavailable] = useState(false);
  const [loading, setLoading] = useState(false);
  const [actionBusyKey, setActionBusyKey] = useState<string | null>(null);
  const [expanded, setExpanded] = useState(false);
  const [userToggled, setUserToggled] = useState(false);
  const [notice, setNotice] = useState("");
  const [actionError, setActionError] = useState("");

  const awaitingFocusRecheckRef = useRef(false);
  const lastFocusRecheckAtRef = useRef(0);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const runCheck = useCallback(async () => {
    setLoading(true);
    setActionError("");
    try {
      let next: DesktopDoctorReportView | null = null;
      if (hasDesktopDoctor && bridge?.doctor) {
        const res = await bridge.doctor();
        next = {
          ...res,
          checks: Array.isArray(res.checks) ? res.checks.map(normalizeCheck) : [],
          remediation: Array.isArray(res.remediation) ? res.remediation : [],
        };
      } else {
        const res = await callV1<DesktopDoctorReportView>("/api/v1/browser/desktop_doctor", {});
        if ("status" in res) {
          setUnavailable(true);
          onReportLoaded?.(null);
          return;
        }
        next = {
          ...res,
          checks: Array.isArray(res.checks) ? res.checks.map(normalizeCheck) : [],
          remediation: Array.isArray(res.remediation) ? res.remediation : [],
        };
      }

      if (!next || !Array.isArray(next.checks) || next.checks.length === 0) {
        if (!mountedRef.current) return;
        setUnavailable(true);
        setReport(null);
        onReportLoaded?.(null);
        return;
      }

      if (!mountedRef.current) return;
      setUnavailable(false);
      setReport(next);
      onReportLoaded?.(next);
      if (!userToggled) {
        setExpanded(!next.ok);
      }
      if (next.ok) {
        awaitingFocusRecheckRef.current = false;
      }
    } catch (err) {
      if (!mountedRef.current) return;
      if (err instanceof V1Error && (err.status === 403 || err.status === 404)) {
        setUnavailable(true);
        setReport(null);
        onReportLoaded?.(null);
        return;
      }
      setActionError(errorText(err));
    } finally {
      if (mountedRef.current) {
        setLoading(false);
      }
    }
  }, [bridge, hasDesktopDoctor, onReportLoaded, userToggled]);

  useEffect(() => {
    void runCheck();
  }, [runCheck, refreshSignal]);

  // Auto-recheck (throttled to 1s) when the operator returns focus from macOS System Settings.
  useEffect(() => {
    const onFocus = () => {
      if (!awaitingFocusRecheckRef.current) return;
      const now = Date.now();
      if (now - lastFocusRecheckAtRef.current < 1000) return;
      lastFocusRecheckAtRef.current = now;
      void runCheck();
    };
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [runCheck]);

  const handleRequestPermissions = async () => {
    setActionError("");
    setNotice("");
    if (typeof bridge?.requestPermissions === "function") {
      setActionBusyKey("request-permissions");
      try {
        const res = await bridge.requestPermissions();
        if (!res.ok) {
          setActionError(res.error || tx("请求 macOS 系统授权失败", "Failed to request macOS permissions"));
        } else {
          awaitingFocusRecheckRef.current = true;
          setNotice(
            tx(
              "已向 macOS 注册 Looper Computer Use，请在系统设置中勾选开关，完成后切回窗口将自动复检。",
              "Registered Looper Computer Use with macOS. Toggle it on in System Settings and return here to auto-recheck.",
            ),
          );
          await runCheck();
        }
      } catch (err) {
        setActionError(errorText(err));
      } finally {
        setActionBusyKey(null);
      }
      return;
    }
    const copied = await copyCommandText("looper desktop request-permissions");
    setNotice(
      copied
        ? tx("已复制命令：looper desktop request-permissions", "Copied command: looper desktop request-permissions")
        : tx("请在终端执行：looper desktop request-permissions", "Run in terminal: looper desktop request-permissions"),
    );
  };

  const handleOpenSettings = async (pane: DesktopSystemSettingsPane) => {
    setActionError("");
    setNotice("");
    if (typeof bridge?.openSystemSettings === "function") {
      setActionBusyKey(`settings:${pane}`);
      try {
        const res = await bridge.openSystemSettings(pane);
        if (!res.ok) {
          setActionError(res.error || tx("无法打开系统设置", "Failed to open System Settings"));
        } else {
          awaitingFocusRecheckRef.current = true;
          setNotice(
            pane === "accessibility"
              ? tx(
                  "已打开系统设置 > 隐私与安全性 > 辅助功能，授权后切回窗口将自动复检。",
                  "Opened System Settings > Privacy & Security > Accessibility. Return here to auto-recheck.",
                )
              : tx(
                  "已打开系统设置 > 隐私与安全性 > 屏幕录制，授权后切回窗口将自动复检。",
                  "Opened System Settings > Privacy & Security > Screen Recording. Return here to auto-recheck.",
                ),
          );
        }
      } catch (err) {
        setActionError(errorText(err));
      } finally {
        setActionBusyKey(null);
      }
      return;
    }
    setNotice(
      pane === "accessibility"
        ? tx(
            "请在 macOS「系统设置 > 隐私与安全性 > 辅助功能」中勾选 com.looper.desktop，完成后点击「立即复检」。",
            "Grant com.looper.desktop in macOS System Settings > Privacy & Security > Accessibility, then click Recheck.",
          )
        : tx(
            "请在 macOS「系统设置 > 隐私与安全性 > 屏幕录制」中勾选 com.looper.desktop，完成后点击「立即复检」。",
            "Grant com.looper.desktop in macOS System Settings > Privacy & Security > Screen Recording, then click Recheck.",
          ),
    );
  };

  const handleInstallAgent = async () => {
    setActionError("");
    setNotice("");
    if (typeof bridge?.installAgent === "function") {
      setActionBusyKey("install");
      try {
        const res = await bridge.installAgent();
        if (!res.ok) {
          setActionError(res.error || tx("安装 Mode C 服务失败", "Failed to install Mode C service"));
        } else {
          setNotice(tx("已安装并加载 Aqua LaunchAgent，正在复检…", "Aqua LaunchAgent installed. Rechecking…"));
          onServiceMutated?.();
          await runCheck();
        }
      } catch (err) {
        setActionError(errorText(err));
      } finally {
        setActionBusyKey(null);
      }
      return;
    }
    const copied = await copyCommandText("looper desktop install-agent");
    setNotice(
      copied
        ? tx("已复制命令：looper desktop install-agent", "Copied command: looper desktop install-agent")
        : tx("请在终端执行：looper desktop install-agent", "Run in terminal: looper desktop install-agent"),
    );
  };

  const handleRestart = async () => {
    setActionError("");
    setNotice("");
    if (typeof bridge?.restart === "function") {
      setActionBusyKey("restart");
      try {
        const res = await bridge.restart();
        if (!res.ok) {
          setActionError(res.error || tx("重启 Mode C 服务失败", "Failed to restart Mode C service"));
        } else {
          setNotice(tx("Mode C 后台服务已重启，正在复检…", "Mode C daemon restarted. Rechecking…"));
          onServiceMutated?.();
          await runCheck();
        }
      } catch (err) {
        setActionError(errorText(err));
      } finally {
        setActionBusyKey(null);
      }
      return;
    }
    const copied = await copyCommandText("looper desktop restart");
    setNotice(
      copied
        ? tx("已复制命令：looper desktop restart", "Copied command: looper desktop restart")
        : tx("请在终端执行：looper desktop restart", "Run in terminal: looper desktop restart"),
    );
  };

  const handleReleaseLease = async () => {
    setActionError("");
    setNotice("");
    if (typeof bridge?.stop === "function") {
      setActionBusyKey("release_lease");
      try {
        const res = await bridge.stop();
        if (!res.ok && res.error) {
          setActionError(res.error);
        } else {
          setNotice(tx("已释放机器独占租约，正在复检…", "Machine lease released. Rechecking…"));
          onServiceMutated?.();
          await runCheck();
        }
      } catch (err) {
        setActionError(errorText(err));
      } finally {
        setActionBusyKey(null);
      }
      return;
    }
    const copied = await copyCommandText("looper desktop stop");
    setNotice(
      copied
        ? tx("已复制命令：looper desktop stop", "Copied command: looper desktop stop")
        : tx("请在终端执行：looper desktop stop", "Run in terminal: looper desktop stop"),
    );
  };

  const checks = report?.checks ?? [];
  const passedCount = useMemo(() => checks.filter((item) => item.ok).length, [checks]);
  const totalCount = checks.length;
  const allGreen = Boolean(report?.ok) && totalCount > 0 && passedCount === totalCount;

  if (unavailable || (!loading && !report && !actionError)) {
    return null;
  }

  const toggleExpand = () => {
    setUserToggled(true);
    setExpanded((prev) => !prev);
  };

  const renderCheckAction = (check: DesktopDoctorCheckItem) => {
    const busy = actionBusyKey !== null || loading;
    if (check.id === "accessibility_permission" && !check.ok) {
      return (
        <div className="flex flex-wrap items-center gap-1.5">
          {typeof bridge?.requestPermissions === "function" && (
            <Button
              type="button"
              size="sm"
              variant="default"
              className="h-6 gap-1 px-2 text-[11px]"
              disabled={busy}
              data-doctor-action="request-permissions-accessibility"
              onClick={() => void handleRequestPermissions()}
            >
              <ShieldCheck className="h-3 w-3" aria-hidden="true" />
              <span>{tx("请求系统授权", "Register in System Settings")}</span>
            </Button>
          )}
          {typeof bridge?.openSystemSettings === "function" && (
            <Button
              type="button"
              size="sm"
              variant={typeof bridge?.requestPermissions === "function" ? "outline" : "default"}
              className="h-6 gap-1 px-2 text-[11px]"
              disabled={busy}
              data-doctor-action="open-accessibility"
              onClick={() => void handleOpenSettings("accessibility")}
            >
              <ExternalLink className="h-3 w-3" aria-hidden="true" />
              <span>{tx("打开系统设置", "Open System Settings")}</span>
            </Button>
          )}
          <Button
            type="button"
            size="sm"
            variant="outline"
            className="h-6 gap-1 px-2 text-[11px]"
            disabled={busy}
            data-doctor-action="recheck-accessibility"
            onClick={() => void runCheck()}
          >
            <RefreshCw className={cn("h-3 w-3", loading && "animate-spin")} aria-hidden="true" />
            <span>{tx("立即复检", "Recheck")}</span>
          </Button>
        </div>
      );
    }

    if (check.id === "screen_recording_permission" && !check.ok) {
      return (
        <div className="flex flex-wrap items-center gap-1.5">
          {typeof bridge?.requestPermissions === "function" && (
            <Button
              type="button"
              size="sm"
              variant="default"
              className="h-6 gap-1 px-2 text-[11px]"
              disabled={busy}
              data-doctor-action="request-permissions-screen-recording"
              onClick={() => void handleRequestPermissions()}
            >
              <ShieldCheck className="h-3 w-3" aria-hidden="true" />
              <span>{tx("请求系统授权", "Register in System Settings")}</span>
            </Button>
          )}
          {typeof bridge?.openSystemSettings === "function" && (
            <Button
              type="button"
              size="sm"
              variant={typeof bridge?.requestPermissions === "function" ? "outline" : "default"}
              className="h-6 gap-1 px-2 text-[11px]"
              disabled={busy}
              data-doctor-action="open-screen-recording"
              onClick={() => void handleOpenSettings("screen_recording")}
            >
              <ExternalLink className="h-3 w-3" aria-hidden="true" />
              <span>{tx("打开系统设置", "Open System Settings")}</span>
            </Button>
          )}
          <Button
            type="button"
            size="sm"
            variant="outline"
            className="h-6 gap-1 px-2 text-[11px]"
            disabled={busy}
            data-doctor-action="recheck-screen-recording"
            onClick={() => void runCheck()}
          >
            <RefreshCw className={cn("h-3 w-3", loading && "animate-spin")} aria-hidden="true" />
            <span>{tx("立即复检", "Recheck")}</span>
          </Button>
        </div>
      );
    }

    if (check.id === "launch_agent_plist" && !check.ok) {
      return (
        <Button
          type="button"
          size="sm"
          variant="outline"
          className="h-6 gap-1 px-2 text-[11px]"
          disabled={busy}
          data-doctor-action="install-agent"
          onClick={() => void handleInstallAgent()}
        >
          {typeof bridge?.installAgent === "function" ? (
            <>
              <Wrench className="h-3 w-3" aria-hidden="true" />
              <span>{tx("一键安装服务", "Install Service")}</span>
            </>
          ) : (
            <>
              <Copy className="h-3 w-3" aria-hidden="true" />
              <span>{tx("复制安装命令", "Copy Install Cmd")}</span>
            </>
          )}
        </Button>
      );
    }

    if ((check.id === "launchctl_service" || check.id === "socket_ipc") && !check.ok) {
      return (
        <Button
          type="button"
          size="sm"
          variant="outline"
          className="h-6 gap-1 px-2 text-[11px]"
          disabled={busy}
          data-doctor-action="restart-service"
          onClick={() => void handleRestart()}
        >
          {typeof bridge?.restart === "function" ? (
            <>
              <RotateCw className="h-3 w-3" aria-hidden="true" />
              <span>{tx("重启服务", "Restart Service")}</span>
            </>
          ) : (
            <>
              <Copy className="h-3 w-3" aria-hidden="true" />
              <span>{tx("复制重启命令", "Copy Restart Cmd")}</span>
            </>
          )}
        </Button>
      );
    }

    if (check.id === "helper_signature" && !check.ok) {
      return (
        <Button
          type="button"
          size="sm"
          variant="outline"
          className="h-6 gap-1 px-2 text-[11px]"
          disabled={busy}
          data-doctor-action="resign-helper"
          onClick={() => void handleInstallAgent()}
        >
          {typeof bridge?.installAgent === "function" ? (
            <>
              <Wrench className="h-3 w-3" aria-hidden="true" />
              <span>{tx("重新安装并签名", "Reinstall & Sign")}</span>
            </>
          ) : (
            <>
              <Copy className="h-3 w-3" aria-hidden="true" />
              <span>{tx("复制修复命令", "Copy Fix Cmd")}</span>
            </>
          )}
        </Button>
      );
    }

    if (check.id === "machine_lease" && check.state === "held") {
      return (
        <Button
          type="button"
          size="sm"
          variant="outline"
          className="h-6 gap-1 px-2 text-[11px]"
          disabled={busy}
          data-doctor-action="release-lease"
          onClick={() => void handleReleaseLease()}
        >
          <Unlock className="h-3 w-3" aria-hidden="true" />
          <span>{tx("释放租约", "Release Lease")}</span>
        </Button>
      );
    }

    return null;
  };

  return (
    <section
      data-desktop-doctor-checklist=""
      data-doctor-state={allGreen ? "ready" : "attention"}
      aria-label={tx("Mode C 7 项环境体检", "Mode C 7-Point Doctor Checklist")}
      className={cn(
        "rounded-md border px-2.5 py-2 text-xs",
        allGreen
          ? "border-success/30 bg-success/5"
          : "border-warning/40 bg-warning/5",
      )}
    >
      {/* Compact Header Row */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <button
          type="button"
          onClick={toggleExpand}
          aria-expanded={expanded}
          data-doctor-toggle=""
          className="inline-flex min-w-0 items-center gap-1.5 text-left font-medium text-foreground transition-colors hover:text-primary focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
        >
          {expanded ? (
            <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
          ) : (
            <ChevronRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
          )}
          {allGreen ? (
            <ShieldCheck className="h-3.5 w-3.5 shrink-0 text-success" aria-hidden="true" />
          ) : (
            <ShieldAlert className="h-3.5 w-3.5 shrink-0 text-warning" aria-hidden="true" />
          )}
          <span className="truncate">
            {allGreen
              ? tx(`Mode C 环境就绪（${passedCount}/${totalCount}）`, `Mode C Ready (${passedCount}/${totalCount})`)
              : tx(
                  `Mode C 环境需处理（${passedCount}/${totalCount || 7}）`,
                  `Mode C Needs Attention (${passedCount}/${totalCount || 7})`,
                )}
          </span>
        </button>

        <div className="flex items-center gap-1.5">
          <Button
            type="button"
            size="sm"
            variant="ghost"
            className="h-6 px-2 text-[11px] text-muted-foreground hover:text-foreground"
            onClick={toggleExpand}
          >
            {expanded ? tx("收起详情", "Collapse") : tx("展开详情", "Details")}
          </Button>
          <Button
            type="button"
            size="sm"
            variant="outline"
            className="h-6 gap-1 px-2 text-[11px]"
            disabled={loading}
            data-doctor-recheck=""
            onClick={() => void runCheck()}
          >
            <RefreshCw className={cn("h-3 w-3", loading && "animate-spin")} aria-hidden="true" />
            <span>{tx("复检", "Recheck")}</span>
          </Button>
        </div>
      </div>

      {/* Dismissible Notice / Error */}
      {notice && (
        <div
          role="status"
          data-doctor-notice=""
          className="mt-2 flex items-start justify-between gap-2 rounded border border-success/40 bg-success/10 px-2 py-1 text-[11px] text-success"
        >
          <span className="min-w-0 break-words">{notice}</span>
          <button
            type="button"
            aria-label={tx("关闭提示", "Dismiss")}
            onClick={() => setNotice("")}
            className="shrink-0 rounded p-0.5 text-current opacity-80 hover:opacity-100"
          >
            <X className="h-3 w-3" aria-hidden="true" />
          </button>
        </div>
      )}
      {actionError && (
        <div
          role="alert"
          data-doctor-error=""
          className="mt-2 flex items-start justify-between gap-2 rounded border border-destructive/40 bg-destructive/10 px-2 py-1 text-[11px] text-destructive"
        >
          <span className="min-w-0 break-words">{actionError}</span>
          <button
            type="button"
            aria-label={tx("关闭提示", "Dismiss")}
            onClick={() => setActionError("")}
            className="shrink-0 rounded p-0.5 text-current opacity-80 hover:opacity-100"
          >
            <X className="h-3 w-3" aria-hidden="true" />
          </button>
        </div>
      )}

      {/* Expanded 7-Point Status Lights */}
      {expanded && checks.length > 0 && (
        <ul className="mt-2 space-y-1.5 border-t border-border/60 pt-2" data-doctor-check-list="">
          {checks.map((check) => {
            const labelPair = CHECK_LABELS[check.id] ?? { zh: check.id, en: check.id };
            const isWarn = !check.ok && check.status === "warn";
            const StatusIcon = check.ok ? CheckCircle2 : isWarn ? AlertTriangle : XCircle;
            const statusColor = check.ok
              ? "text-success"
              : isWarn
                ? "text-warning"
                : "text-destructive";
            const metaBadges: string[] = [];
            if (check.id === "socket_ipc" && typeof check.latencyMs === "number") {
              metaBadges.push(`${check.latencyMs} ms`);
            }
            if (check.id === "helper_signature" && check.identifier) {
              metaBadges.push(check.identifier);
            }
            if (check.id === "machine_lease" && check.state) {
              metaBadges.push(
                check.state === "held" && check.holderSessionId
                  ? tx(`占用: ${check.holderSessionId}`, `Held: ${check.holderSessionId}`)
                  : check.state === "idle"
                    ? tx("空闲", "Idle")
                    : check.state,
              );
            }

            return (
              <li
                key={check.id}
                data-doctor-check={check.id}
                data-doctor-check-status={check.ok ? "ok" : check.status}
                className="flex flex-wrap items-start justify-between gap-2 rounded border border-border/60 bg-card/80 px-2 py-1.5"
              >
                <div className="min-w-0 flex-1 space-y-0.5">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <StatusIcon className={cn("h-3.5 w-3.5 shrink-0", statusColor)} aria-hidden="true" />
                    <span className="font-medium text-foreground">{tx(labelPair.zh, labelPair.en)}</span>
                    <Badge
                      variant={check.ok ? "outline" : "secondary"}
                      className={cn(
                        "h-4 px-1 text-[10px]",
                        check.ok && "border-success/40 text-success",
                        !check.ok && isWarn && "border-warning/40 text-warning",
                        !check.ok && !isWarn && "border-destructive/40 text-destructive",
                      )}
                    >
                      {check.ok
                        ? tx("正常", "OK")
                        : isWarn
                          ? tx("警告", "Warn")
                          : tx("缺失", "Fail")}
                    </Badge>
                    {metaBadges.map((meta) => (
                      <Badge key={meta} variant="outline" className="h-4 px-1 font-mono text-[10px]">
                        {meta}
                      </Badge>
                    ))}
                  </div>
                  <p className="break-words text-[11px] text-muted-foreground">{check.detail}</p>
                </div>
                <div className="shrink-0">{renderCheckAction(check)}</div>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
