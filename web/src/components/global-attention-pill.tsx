import { useEffect, useState } from "react";
import { BellRing } from "lucide-react";
import { attentionSettingsGet, fetchAttention } from "@/lib/api-attention";
import { useWorkLocale } from "@/lib/i18n";
import { startRealtimeTopic } from "@/lib/polling";
import { cn } from "@/lib/utils";

const FALLBACK_POLL_INTERVAL_MS = 30_000;
const ATTENTION_TOPICS = [
  "attention.changed",
  "gate.changed",
  "task.changed",
  "schedule.changed",
  "intent.changed",
  "ledger.changed",
  "work_item.updated",
  "work_item.needs_you",
] as const;

interface GlobalAttentionPillProps {
  collapsed?: boolean;
  onJumpWork: () => void;
  onCountChange?: (total: number) => void;
}

/** Compact soft sidebar pill surfacing pending operator attention count outside <nav>. */
export function GlobalAttentionPill({ collapsed = false, onJumpWork, onCountChange }: GlobalAttentionPillProps) {
  const { tx } = useWorkLocale();
  const [total, setTotal] = useState<number>(0);

  useEffect(() => {
    onCountChange?.(total);
  }, [total, onCountChange]);

  useEffect(() => {
    let live = true;
    let activeController: AbortController | null = null;

    const load = (externalSignal?: AbortSignal) => {
      activeController?.abort();
      const controller = new AbortController();
      activeController = controller;
      const signal = externalSignal ?? controller.signal;
      return attentionSettingsGet(signal)
        .then((settings) => {
          if (!live || signal.aborted) return;
          if (!settings?.enabled) {
            setTotal(0);
            return;
          }
          return fetchAttention(signal).then((summary) => {
            if (live && !signal.aborted) {
              setTotal(Math.max(0, Number(summary?.total) || 0));
            }
          });
        })
        .catch(() => {
          if (live && !signal.aborted) setTotal(0);
        });
    };

    const stop = startRealtimeTopic(ATTENTION_TOPICS, (signal) => load(signal), {
      fallbackPollMs: FALLBACK_POLL_INTERVAL_MS,
    });
    const onRefresh = () => { void load(); };
    window.addEventListener("looper:attention-changed", onRefresh);
    window.addEventListener("looper:gates-changed", onRefresh);
    return () => {
      live = false;
      activeController?.abort();
      stop();
      window.removeEventListener("looper:attention-changed", onRefresh);
      window.removeEventListener("looper:gates-changed", onRefresh);
    };
  }, []);

  if (total <= 0) return null;

  const badgeText = total > 99 ? "99+" : String(total);
  const label = tx(
    `${total} 项待你处理，点击前往工作项`,
    `${total} ${total === 1 ? "item needs" : "items need"} your attention, click to open Work Items`,
  );

  const handleClick = () => {
    if (typeof window !== "undefined") {
      window.location.hash = "#work-items";
    }
    onJumpWork();
  };

  return (
    <div className={cn("shrink-0 px-2 pt-2", collapsed && "lg:px-1.5")}>
      <button
        type="button"
        data-global-attention-pill=""
        onClick={handleClick}
        aria-label={label}
        title={label}
        className={cn(
          "relative flex w-full items-center gap-2 rounded-full border border-warning/35 bg-warning/15 px-2.5 py-1.5 text-xs font-medium text-warning transition-colors hover:bg-warning/25 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
          collapsed && "lg:mx-auto lg:h-8 lg:w-8 lg:justify-center lg:rounded-lg lg:border-transparent lg:bg-warning/12 lg:px-0 lg:py-0",
        )}
      >
        <BellRing className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        <span className={cn("min-w-0 flex-1 truncate text-left", collapsed && "lg:hidden")}>{tx("待你处理", "Needs attention")}</span>
        <span
          className={cn(
            "shrink-0 rounded-full bg-warning/20 px-1.5 py-0.5 text-[11px] font-semibold tabular-nums leading-none",
            collapsed && "lg:absolute lg:-right-0.5 lg:-top-0.5 lg:bg-warning lg:px-1 lg:py-0.5 lg:text-[9px] lg:text-background",
          )}
        >
          {badgeText}
        </span>
      </button>
    </div>
  );
}
