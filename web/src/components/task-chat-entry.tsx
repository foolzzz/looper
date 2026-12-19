import { useEffect, useId, useState } from "react";
import { MessageSquare } from "lucide-react";
import { buttonVariants } from "@/components/ui/button";
import { fetchChatTargets, type ChatTargetInfo } from "@/lib/api";
import { useLocale } from "@/lib/i18n";
import { startRealtimeTopic } from "@/lib/polling";

type Availability = { targets: ChatTargetInfo[]; reasonKey?: "checking" | "unavailable" };
const CHECKING: Availability = { targets: [], reasonKey: "checking" };

/** Shared by the page's rows; detail reads once rather than adding another polling cycle. */
export function useTaskChatTargets(enabled = true, mode: "once" | "poll" = "poll"): Availability {
  const [availability, setAvailability] = useState<Availability>(CHECKING);
  useEffect(() => {
    setAvailability(CHECKING);
    if (!enabled) return;
    return startRealtimeTopic(["task.changed", "system.changed"], async signal => {
      try {
        const targets = await fetchChatTargets(signal);
        if (!signal.aborted) setAvailability({ targets });
      } catch {
        if (!signal.aborted) setAvailability({ targets: [], reasonKey: "unavailable" });
      }
      return mode === "once";
    }, { fallbackPollMs: 10_000 });
  }, [enabled, mode]);
  return availability;
}

export function TaskChatEntry({
  taskId,
  availability,
  coordinatorMode,
}: {
  taskId: string;
  availability: Availability;
  coordinatorMode?: string | null;
}) {
  const reasonId = useId();
  const { tx } = useLocale();
  const planner = availability.targets.find(t => t.kind === "planner" && t.task_id === taskId && t.can_send);
  const canChat = Boolean(planner) || coordinatorMode === "employee";
  const reason = availability.reasonKey === "checking"
    ? tx("正在检查对话可用性", "Checking chat availability")
    : availability.reasonKey === "unavailable"
      ? tx("无法检查对话可用性", "Chat availability could not be checked")
      : tx("仅规划者运行中的任务可发起对话", "Only tasks with a running Planner can be chatted with");
  const className = buttonVariants({ variant: "outline", size: "sm", className: "shrink-0 gap-1.5" });
  const labelText = tx("与此任务对话", "Talk to this task");
  const label = <><MessageSquare className="h-3.5 w-3.5" aria-hidden="true" />{labelText}</>;

  return canChat ? (
    <a
      href={`#work/task/${encodeURIComponent(taskId)}`}
      onClick={event => event.stopPropagation()}
      className={`${className} text-primary hover:bg-accent`}
    >
      {label}
    </a>
  ) : (
    <span className="inline-flex max-w-64 flex-col items-start gap-1 max-sm:w-full max-sm:max-w-none" onClick={event => event.stopPropagation()}>
      <span
        role="link"
        aria-label={labelText}
        aria-disabled="true"
        aria-describedby={reasonId}
        tabIndex={0}
        title={reason}
        className={`${className} cursor-not-allowed text-muted-foreground opacity-50`}
      >
        {label}
      </span>
      <span id={reasonId} className="text-xs text-muted-foreground">{reason}</span>
    </span>
  );
}
