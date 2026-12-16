import { useCallback, useEffect, useRef, useState } from "react";
import { ArrowUpRight } from "lucide-react";
import { WorkCollapsibleSection } from "@/components/work-collapsible-section";
import { isPlainClick } from "@/components/work-row";
import { fetchGates, GATES_CHANGED_EVENT, type GateListRow } from "@/lib/api";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { useWaitingGates } from "@/lib/use-waiting-gates";
import { cn } from "@/lib/utils";
import type { WorkSelection } from "@/lib/work";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const HEADER_ICON_BTN = `flex h-6 w-6 shrink-0 pointer-coarse:h-11 pointer-coarse:w-11 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:opacity-45 ${FOCUS}`;

export function WorkUserGates({
  selection,
  onOpenTask,
  onOpenGates,
}: {
  selection: WorkSelection;
  onOpenTask: (taskId: string) => void;
  onOpenGates?: () => void;
}) {
  const { tx } = useWorkLocale();
  const waitingCount = useWaitingGates();
  const [rows, setRows] = useState<GateListRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const seqRef = useRef(0);

  const load = useCallback(() => {
    const token = ++seqRef.current;
    setError(null);
    fetchGates({ state: "open", waitingOn: "user", limit: 15 })
      .then((list) => {
        if (seqRef.current !== token) return;
        setRows(list.gates ?? []);
        setLoading(false);
      })
      .catch((err: unknown) => {
        if (seqRef.current !== token) return;
        setError(errorText(err));
        setLoading(false);
      });
  }, []);

  useEffect(() => {
    load();
  }, [load, waitingCount]);

  useEffect(() => {
    const onChanged = () => load();
    window.addEventListener(GATES_CHANGED_EVENT, onChanged);
    return () => {
      window.removeEventListener(GATES_CHANGED_EVENT, onChanged);
      seqRef.current += 1;
    };
  }, [load]);

  const effectiveCount = waitingCount !== null ? waitingCount : rows.length;
  const selectedTaskId = selection.kind === "task" ? selection.taskId : "";

  return (
    <WorkCollapsibleSection
      id="gates"
      title={tx("待确认门禁", "User Gates")}
      ariaLabel="User Gates"
      count={effectiveCount > 0 ? effectiveCount : undefined}
      defaultOpen={effectiveCount > 0}
      bodyClassName="px-1.5 pb-1.5"
      actions={
        onOpenGates ? (
          <button
            type="button"
            onClick={onOpenGates}
            aria-label={tx("查看全部门禁", "View all gates")}
            title={tx("查看全部门禁", "View all gates")}
            className={HEADER_ICON_BTN}
          >
            <ArrowUpRight className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        ) : undefined
      }
    >
      {loading && rows.length === 0 ? (
        <p className="px-2 py-1 text-[11px] text-muted-foreground">{tx("正在加载…", "Loading…")}</p>
      ) : error && rows.length === 0 ? (
        <div role="alert" className="flex items-center gap-2 px-2 py-1 text-[11px] text-destructive">
          <span className="min-w-0 flex-1 truncate">{error}</span>
          <button type="button" onClick={load} className={cn("shrink-0 text-foreground underline", FOCUS)}>
            {tx("重试", "Retry")}
          </button>
        </div>
      ) : rows.length === 0 ? (
        <p className="px-2 py-1 text-[11px] text-muted-foreground">{tx("暂无待确认门禁", "No open user gates")}</p>
      ) : (
        <div className="space-y-0.5">
          {rows.map((row) => {
            const taskId = row.task.task_id;
            const current = selectedTaskId === taskId;
            const title = row.task.name || taskId;
            const subtitle = [row.gate.step, row.task.project_name].filter(Boolean).join(" · ");
            return (
              <a
                key={`${taskId}:${row.gate.step_id}`}
                href={`#work/task/${encodeURIComponent(taskId)}`}
                aria-current={current ? "page" : undefined}
                onClick={(event) => {
                  if (!isPlainClick(event)) return;
                  event.preventDefault();
                  onOpenTask(taskId);
                }}
                className={cn(
                  "flex w-full flex-col gap-0.5 rounded-lg px-2 py-1.5 text-left transition-colors pointer-coarse:min-h-11",
                  current
                    ? "bg-muted/85 font-medium text-foreground"
                    : "text-foreground/85 hover:bg-accent/75 hover:text-foreground",
                  FOCUS,
                )}
              >
                <span className="truncate text-[12.5px] leading-[1.35] font-medium">{title}</span>
                <span className="inline-flex min-w-0 items-center gap-1.5 text-[11px] leading-tight text-muted-foreground">
                  <span aria-hidden="true" className="h-1.5 w-1.5 shrink-0 rounded-full bg-warning" />
                  <span className="min-w-0 truncate">{subtitle || tx("等待你回复", "Waiting for your reply")}</span>
                  {row.agenda_open > 0 && (
                    <span className="shrink-0 tabular-nums">
                      {tx(`· ${row.agenda_open} 问`, `· ${row.agenda_open} ${row.agenda_open === 1 ? "q" : "qs"}`)}
                    </span>
                  )}
                </span>
              </a>
            );
          })}
        </div>
      )}
    </WorkCollapsibleSection>
  );
}
