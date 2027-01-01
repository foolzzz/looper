import { useEffect, useRef, useState } from "react";
import { RefreshCw, WifiOff, X } from "lucide-react";
import { useWorkLocale } from "@/lib/i18n";
import {
  realtimeHub,
  type RealtimeConnectionState,
  type RealtimeHub,
} from "@/lib/realtime-hub";
import { cn } from "@/lib/utils";

const DEFAULT_SHOW_DELAY_MS = 1500;

export interface RealtimeReconnectBannerProps {
  hub?: RealtimeHub;
  showDelayMs?: number;
  className?: string;
}

/**
 * Subtle, non-blocking, dismissible top pill shown only when the shared SSE
 * stream stays disconnected for > 1.5s (or during server drain). Never blocks
 * interaction, never wipes drafts or scroll position.
 */
export function RealtimeReconnectBanner({
  hub = realtimeHub,
  showDelayMs = DEFAULT_SHOW_DELAY_MS,
  className,
}: RealtimeReconnectBannerProps) {
  const { tx } = useWorkLocale();
  const [connState, setConnState] = useState<RealtimeConnectionState>(() => hub.getState());
  const [visible, setVisible] = useState(false);
  const [dismissed, setDismissed] = useState(false);
  const [draining, setDraining] = useState(false);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    const clearTimer = () => {
      if (timerRef.current !== null) {
        clearTimeout(timerRef.current);
        timerRef.current = null;
      }
    };

    const unsubConn = hub.onConnectionChange((next) => {
      setConnState(next);
      if (next === "open") {
        clearTimer();
        setVisible(false);
        setDismissed(false);
        setDraining(false);
        return;
      }
      if (next === "disconnected" && hub.getSubscriberCount() > 0) {
        clearTimer();
        timerRef.current = setTimeout(() => {
          timerRef.current = null;
          if (hub.getState() !== "open" && hub.getSubscriberCount() > 0) {
            setVisible(true);
          }
        }, showDelayMs);
      }
    });

    const unsubDrain = hub.onDraining(() => {
      setDraining(true);
      setDismissed(false);
      setVisible(true);
    });

    return () => {
      clearTimer();
      unsubConn();
      unsubDrain();
    };
  }, [hub, showDelayMs]);

  if (!visible || dismissed || connState === "open") {
    return null;
  }

  const isReconnecting = connState === "connecting";

  return (
    <div
      role="status"
      aria-live="polite"
      data-realtime-reconnect-banner=""
      className={cn(
        "flex shrink-0 items-center justify-between gap-2 border-b border-warning/30 bg-warning/10 px-3 py-1.5 text-xs text-foreground",
        className,
      )}
    >
      <div className="flex min-w-0 items-center gap-2">
        {isReconnecting ? (
          <RefreshCw
            className="h-3.5 w-3.5 shrink-0 text-warning motion-safe:animate-spin"
            aria-hidden="true"
          />
        ) : (
          <WifiOff className="h-3.5 w-3.5 shrink-0 text-warning" aria-hidden="true" />
        )}
        <span className="truncate">
          {draining
            ? tx(
                "服务端正在热重启，实时事件流自动无损续连中（草稿与滚动位置已保留）…",
                "Server is restarting — seamlessly resuming realtime stream (drafts and scroll preserved)…",
              )
            : isReconnecting
              ? tx(
                  "实时事件流重连中，已保留当前草稿与滚动位置…",
                  "Reconnecting realtime stream — drafts and scroll position preserved…",
                )
              : tx(
                  "实时连接暂时断开，正在按 Last-Event-ID 自动恢复…",
                  "Realtime connection interrupted — resuming automatically via Last-Event-ID…",
                )}
        </span>
      </div>
      <div className="flex shrink-0 items-center gap-1.5">
        <button
          type="button"
          data-realtime-reconnect-now=""
          disabled={isReconnecting}
          onClick={() => hub.reconnectNow()}
          className="inline-flex h-6 items-center gap-1 rounded-md border border-warning/40 bg-background/80 px-2 text-[11px] font-medium text-foreground transition-colors hover:bg-accent disabled:opacity-50 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
        >
          <RefreshCw className={cn("h-3 w-3", isReconnecting && "motion-safe:animate-spin")} aria-hidden="true" />
          <span>{tx("立即重连", "Reconnect now")}</span>
        </button>
        <button
          type="button"
          data-realtime-reconnect-dismiss=""
          aria-label={tx("隐藏重连提示", "Dismiss reconnect notice")}
          onClick={() => setDismissed(true)}
          className="flex h-6 w-6 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
        >
          <X className="h-3.5 w-3.5" aria-hidden="true" />
        </button>
      </div>
    </div>
  );
}
