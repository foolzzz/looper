import { useState } from "react";
import { AlertTriangle, CheckCircle2, ChevronDown, ChevronUp, Loader2, MessageSquareWarning } from "lucide-react";
import type { LiveWorkerConsensus } from "@/lib/api-live-workers";
import { useWorkLocale } from "@/lib/i18n";
import { cn } from "@/lib/utils";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

export interface ConsensusStatusBadgeProps {
  consensus?: LiveWorkerConsensus | null;
  /**
   * When rendered inline beside interactive Live Worker seat pills, suppress redundant
   * working/agreed seat summary boxes and only surface consensus-ready or expandable
   * peer/critic open concerns as an overlay popover.
   */
  inlineWithSeats?: boolean;
  className?: string;
}

/**
 * Displays the All-Workers Consensus status pill (`ready` green vs `working_seats` / `open_concerns` amber)
 * with an expandable list of open Peer Critic (`@reviewer` or peer) questions/challenges.
 */
export function ConsensusStatusBadge({
  consensus,
  inlineWithSeats = false,
  className,
}: ConsensusStatusBadgeProps) {
  const { tx } = useWorkLocale();
  const [expanded, setExpanded] = useState(false);

  if (!consensus) return null;

  const { ready, agreed_seats, working_seats, open_concerns } = consensus;
  const isReady = ready && open_concerns.length === 0 && working_seats.length === 0;

  if (inlineWithSeats && !isReady && open_concerns.length === 0) {
    return null;
  }

  const hasDetails = inlineWithSeats
    ? open_concerns.length > 0
    : open_concerns.length > 0 || working_seats.length > 0 || agreed_seats.length > 0;

  const summaryLabel = isReady
    ? tx(
        `全员共识就绪 (${agreed_seats.length})`,
        `Consensus ready (${agreed_seats.length})`,
      )
    : inlineWithSeats
      ? tx(
          `${open_concerns.length} 项待澄清质疑`,
          `${open_concerns.length} open ${open_concerns.length === 1 ? "concern" : "concerns"}`,
        )
      : open_concerns.length > 0 && working_seats.length > 0
        ? tx(
            `${working_seats.length} 席位执行中 · ${open_concerns.length} 项待澄清质疑`,
            `${working_seats.length} working · ${open_concerns.length} open ${open_concerns.length === 1 ? "concern" : "concerns"}`,
          )
        : open_concerns.length > 0
          ? tx(
              `${open_concerns.length} 项同行质疑待达成一致`,
              `${open_concerns.length} open ${open_concerns.length === 1 ? "concern" : "concerns"}`,
            )
          : tx(
              `${working_seats.length} 席位执行中`,
              `${working_seats.length} working`,
            );

  return (
    <div
      data-consensus-badge=""
      data-consensus-state={isReady ? "ready" : "pending"}
      className={cn("relative inline-flex flex-col items-start", className)}
    >
      <button
        type="button"
        data-consensus-toggle=""
        aria-expanded={hasDetails ? expanded : undefined}
        disabled={!hasDetails}
        onClick={() => {
          if (hasDetails) setExpanded((prev) => !prev);
        }}
        className={cn(
          "inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition-colors pointer-coarse:min-h-11",
          FOCUS,
          isReady
            ? "border-success/40 bg-success/12 text-success hover:bg-success/18"
            : "border-warning/45 bg-warning/12 text-warning hover:bg-warning/18",
          !hasDetails && "cursor-default",
        )}
      >
        {isReady ? (
          <CheckCircle2 className="h-3 w-3 shrink-0" aria-hidden="true" />
        ) : open_concerns.length > 0 ? (
          <AlertTriangle className="h-3 w-3 shrink-0" aria-hidden="true" />
        ) : (
          <Loader2 className="h-3 w-3 shrink-0 motion-safe:animate-spin" aria-hidden="true" />
        )}
        <span>{summaryLabel}</span>
        {hasDetails && (
          expanded
            ? <ChevronUp className="h-3 w-3 shrink-0 opacity-75" aria-hidden="true" />
            : <ChevronDown className="h-3 w-3 shrink-0 opacity-75" aria-hidden="true" />
        )}
      </button>

      {expanded && hasDetails && (
        <div
          data-consensus-details=""
          className={cn(
            "w-full min-w-[260px] max-w-md space-y-2 rounded-lg border border-border bg-card p-3 text-xs shadow-sm",
            inlineWithSeats
              ? "absolute left-0 top-full z-30 mt-1.5 w-[min(24rem,calc(100vw-2rem))] shadow-md"
              : "mt-1.5",
          )}
        >
          {!inlineWithSeats && working_seats.length > 0 && (
            <div className="space-y-1">
              <div className="text-[11px] font-medium text-muted-foreground">
                {tx("运行中席位", "Working seats")} ({working_seats.length})
              </div>
              <div className="flex flex-wrap gap-1">
                {working_seats.map((seat) => (
                  <span
                    key={seat}
                    className="rounded border border-warning/35 bg-warning/10 px-1.5 py-0.5 font-mono text-[10px] text-warning"
                  >
                    @{seat}
                  </span>
                ))}
              </div>
            </div>
          )}

          {open_concerns.length > 0 && (
            <div className="space-y-1.5">
              <div className="flex items-center gap-1 text-[11px] font-medium text-warning">
                <MessageSquareWarning className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                <span>{tx("待闭环同行质疑 / 提问", "Open peer / critic concerns")} ({open_concerns.length})</span>
              </div>
              <ul className="space-y-1.5">
                {open_concerns.map((concern) => (
                  <li
                    key={`${concern.thread_id}-${concern.message_id}`}
                    data-consensus-concern={concern.message_id}
                    className="rounded-md border border-warning/30 bg-warning/5 px-2.5 py-1.5"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-1 font-mono text-[10px] text-muted-foreground">
                      <span className="font-semibold text-foreground">
                        @{concern.from} → {concern.to.map((t) => `@${t}`).join(", ")}
                      </span>
                      <span>
                        #T{concern.thread_id} · #{concern.message_id}
                      </span>
                    </div>
                    <p className="mt-1 text-xs leading-snug text-foreground/90 [overflow-wrap:anywhere]">
                      {concern.body_preview}
                    </p>
                  </li>
                ))}
              </ul>
            </div>
          )}

          {!inlineWithSeats && agreed_seats.length > 0 && (
            <div className="space-y-1">
              <div className="text-[11px] font-medium text-muted-foreground">
                {tx("已达成一致席位", "Agreed seats")} ({agreed_seats.length})
              </div>
              <div className="flex flex-wrap gap-1">
                {agreed_seats.map((seat) => (
                  <span
                    key={seat}
                    className="rounded border border-success/35 bg-success/10 px-1.5 py-0.5 font-mono text-[10px] text-success"
                  >
                    @{seat}
                  </span>
                ))}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
