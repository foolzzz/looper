import { useState, type MouseEvent } from "react";
import { Archive, Loader2, Trash2 } from "lucide-react";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";
import { taskTitle, type WorkTask } from "@/lib/work";

const ROW = "flex min-w-0 flex-1 flex-wrap items-center gap-x-1.5 gap-y-0.5 rounded-lg px-2 py-1.5 text-left transition-colors duration-150 motion-reduce:transition-none pointer-coarse:min-h-11 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const ACTION_BTN = "flex h-6 w-6 shrink-0 pointer-coarse:h-9 pointer-coarse:w-9 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-45";

const ARCHIVABLE_STATUSES = new Set(["draft", "init", "stopped", "failed", "cancelled"]);

const TASK_STATUS: Record<string, { label: string; color: string }> = {
  draft: { label: "草稿", color: "bg-muted-foreground" },
  init: { label: "待开始", color: "bg-muted-foreground" },
  running: { label: "运行中", color: "bg-primary" },
  assigned: { label: "已分配", color: "bg-primary" },
  planning: { label: "规划中", color: "bg-primary" },
  executing: { label: "执行中", color: "bg-primary" },
  verifying: { label: "验证中", color: "bg-primary" },
  stopping: { label: "停止中", color: "bg-warning" },
  waiting: { label: "等待中", color: "bg-muted-foreground" },
  pending: { label: "排队中", color: "bg-warning" },
  waiting_user: { label: "等你回复", color: "bg-warning" },
  awaiting_budget: { label: "等你决定花费", color: "bg-warning" },
  handing_back: { label: "交回中", color: "bg-warning" },
  completed: { label: "已完成", color: "bg-success" },
  failed: { label: "失败", color: "bg-destructive" },
  stopped: { label: "已停止", color: "bg-warning" },
  cancelled: { label: "已取消", color: "bg-muted-foreground" },
};

export function isPlainClick(event: MouseEvent): boolean {
  return event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey;
}

export function WorkTaskLink({
  task,
  current,
  onActivate,
  onArchive,
  onDelete,
}: {
  task: WorkTask;
  current: boolean;
  onActivate: () => void;
  onArchive?: (task: WorkTask) => Promise<void> | void;
  onDelete?: (task: WorkTask) => Promise<void> | void;
}) {
  const [confirmingDelete, setConfirmingDelete] = useState(false);
  const [busy, setBusy] = useState<"archive" | "delete" | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const status = task.needs_you && task.waiting_gates > 0
    ? TASK_STATUS.waiting_user : TASK_STATUS[task.status] ?? { label: task.status, color: "bg-muted-foreground" };
  const question = task.gate_question?.trim() ?? "";
  const title = taskTitle(task.title, task.created_at, task.task_id);
  const canArchive = Boolean(onArchive && ARCHIVABLE_STATUSES.has(task.status));
  const canDelete = Boolean(onDelete);
  const hasActions = canArchive || canDelete;

  const runArchive = async () => {
    if (!onArchive || busy) return;
    setBusy("archive");
    setActionError(null);
    try {
      await onArchive(task);
    } catch (err) {
      setActionError(errorText(err));
    } finally {
      setBusy(null);
    }
  };

  const runDelete = async () => {
    if (!onDelete || busy) return;
    setBusy("delete");
    setActionError(null);
    try {
      await onDelete(task);
      setConfirmingDelete(false);
    } catch (err) {
      setActionError(errorText(err));
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="mx-1.5">
      <div className="group relative flex items-center gap-0.5">
        <a
          href={`#work/task/${encodeURIComponent(task.task_id)}`}
          aria-current={current ? "page" : undefined}
          onClick={(event) => {
            if (!isPlainClick(event)) return;
            event.preventDefault();
            onActivate();
          }}
          className={cn(
            ROW,
            current ? "bg-muted/85 font-medium text-foreground" : "text-foreground/85 hover:bg-accent/75 hover:text-foreground",
          )}
        >
          <span data-task-title="" className="w-full min-w-0 truncate text-left text-[12.5px] leading-[1.35] font-medium">{title}</span>
          {question && (
            <span data-gate-question="" title={question} className="w-full min-w-0 truncate text-left text-[11px] leading-tight text-muted-foreground">{question}</span>
          )}
          <span className="inline-flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[11px] leading-tight text-muted-foreground">
            <span aria-hidden="true" className={`h-1.5 w-1.5 shrink-0 rounded-full ${status.color}`} />
            <span>{status.label}{task.waiting_gates > 0 && ` (${task.waiting_gates})`}</span>
            {task.project_name && <span data-project-label="" className="max-w-full truncate">{task.project_name}</span>}
          </span>
          {task.unseen && (
            <span data-unseen="" className="inline-flex items-center gap-1 text-[11px] leading-tight text-muted-foreground">
              <span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-primary" />
              未读
            </span>
          )}
        </a>
        {hasActions && (
          <div
            className={cn(
              "flex shrink-0 items-center gap-0.5 transition-opacity",
              confirmingDelete || busy
                ? "opacity-100"
                : "opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 pointer-coarse:opacity-100",
            )}
          >
            {confirmingDelete ? (
              <>
                <button
                  type="button"
                  disabled={busy !== null}
                  onClick={() => void runDelete()}
                  className="rounded-md bg-destructive px-1.5 py-0.5 text-[11px] font-medium text-destructive-foreground hover:bg-destructive/90 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-45"
                >
                  {busy === "delete" ? "删除中…" : "确认"}
                </button>
                <button
                  type="button"
                  disabled={busy !== null}
                  onClick={() => { setConfirmingDelete(false); setActionError(null); }}
                  className="rounded-md px-1.5 py-0.5 text-[11px] text-muted-foreground hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-45"
                >
                  取消
                </button>
              </>
            ) : (
              <>
                {canArchive && (
                  <button
                    type="button"
                    disabled={busy !== null}
                    onClick={() => void runArchive()}
                    aria-label={`归档任务 ${title}`}
                    title="归档任务"
                    className={ACTION_BTN}
                  >
                    {busy === "archive"
                      ? <Loader2 className="h-3.5 w-3.5 motion-safe:animate-spin" aria-hidden="true" />
                      : <Archive className="h-3.5 w-3.5" aria-hidden="true" />}
                  </button>
                )}
                {canDelete && (
                  <button
                    type="button"
                    disabled={busy !== null}
                    onClick={() => {
                      if (task.status === "draft") {
                        void runDelete();
                      } else {
                        setActionError(null);
                        setConfirmingDelete(true);
                      }
                    }}
                    aria-label={`删除任务 ${title}`}
                    title={task.status === "draft" ? "删除草稿" : "删除任务"}
                    className={cn(ACTION_BTN, "hover:text-destructive")}
                  >
                    {busy === "delete"
                      ? <Loader2 className="h-3.5 w-3.5 motion-safe:animate-spin" aria-hidden="true" />
                      : <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />}
                  </button>
                )}
              </>
            )}
          </div>
        )}
      </div>
      {actionError && (
        <p role="alert" className="px-2 pb-1 text-[11px] text-destructive [overflow-wrap:anywhere]">{actionError}</p>
      )}
    </div>
  );
}
