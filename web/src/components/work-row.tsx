import { useState, type MouseEvent } from "react";
import { Archive, Loader2, Trash2 } from "lucide-react";
import {
  TaskAgentsToggleButton,
  TaskAgentsTree,
  type ActiveTaskAgentsSnapshot,
} from "@/components/work-task-agents";
import type { LiveWorkerSummary } from "@/lib/api-live-workers";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";
import { isArchivableTaskStatus, taskTitle, workStatusLabel, type WorkTask } from "@/lib/work";

const ROW = "flex min-w-0 flex-1 flex-wrap items-center gap-x-1.5 gap-y-0.5 rounded-lg px-2 py-1.5 text-left transition-colors duration-150 motion-reduce:transition-none pointer-coarse:min-h-11 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const ACTION_BTN = "flex h-6 w-6 shrink-0 pointer-coarse:h-9 pointer-coarse:w-9 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-45";

const RUNNING_TASK_STATUSES = new Set([
  "running",
  "assigned",
  "planning",
  "executing",
  "verifying",
]);

const TASK_STATUS_COLOR: Record<string, string> = {
  draft: "bg-muted-foreground",
  init: "bg-muted-foreground",
  running: "bg-primary",
  assigned: "bg-primary",
  planning: "bg-primary",
  executing: "bg-primary",
  verifying: "bg-primary",
  stopping: "bg-warning",
  waiting: "bg-muted-foreground",
  pending: "bg-warning",
  waiting_user: "bg-warning",
  awaiting_budget: "bg-warning",
  handing_back: "bg-warning",
  completed: "bg-success",
  failed: "bg-destructive",
  stopped: "bg-warning",
  cancelled: "bg-muted-foreground",
};

export function isPlainClick(event: MouseEvent): boolean {
  return event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey;
}

export function WorkTaskLink({
  task,
  current,
  selectedLiveWorkerDispatchId = null,
  selectedTaskAgentId = undefined,
  activeTaskAgentsSnapshot = null,
  onActivate,
  onSelectCoordinator,
  onSelectLiveWorker,
  onSelectStepAgent,
  onArchive,
  onDelete,
}: {
  task: WorkTask;
  current: boolean;
  selectedLiveWorkerDispatchId?: string | null;
  selectedTaskAgentId?: string;
  activeTaskAgentsSnapshot?: ActiveTaskAgentsSnapshot | null;
  onActivate: () => void;
  onSelectCoordinator?: (taskId: string) => void;
  onSelectLiveWorker?: (taskId: string, worker: LiveWorkerSummary) => void;
  onSelectStepAgent?: (taskId: string, agentId: string) => void;
  onArchive?: (task: WorkTask) => Promise<void> | void;
  onDelete?: (task: WorkTask) => Promise<void> | void;
}) {
  const { locale, tx } = useWorkLocale();
  const [agentsExpanded, setAgentsExpanded] = useState(false);
  const [confirmingDelete, setConfirmingDelete] = useState(false);
  const [busy, setBusy] = useState<"archive" | "delete" | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const statusKey = task.needs_you && task.waiting_gates > 0 ? "waiting_user" : task.status;
  const status = {
    label: workStatusLabel(statusKey, locale),
    color: TASK_STATUS_COLOR[statusKey] ?? "bg-muted-foreground",
  };
  const question = task.gate_question?.trim() ?? "";
  const title = taskTitle(task.title, task.created_at, task.task_id, locale);
  const canArchive = Boolean(onArchive && isArchivableTaskStatus(task.status));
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
    <div className="mx-1.5" data-work-task-row={task.task_id}>
      <div className="group relative flex items-center gap-0.5">
        <TaskAgentsToggleButton
          taskId={task.task_id}
          taskLabel={title}
          expanded={agentsExpanded}
          onToggle={() => setAgentsExpanded((prev) => !prev)}
        />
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
            {RUNNING_TASK_STATUSES.has(statusKey) ? (
              <Loader2
                aria-hidden="true"
                data-task-running-spinner=""
                className="h-3 w-3 shrink-0 motion-safe:animate-spin text-primary"
              />
            ) : (
              <span aria-hidden="true" className={`h-1.5 w-1.5 shrink-0 rounded-full ${status.color}`} />
            )}
            <span>{status.label}{task.waiting_gates > 0 && ` (${task.waiting_gates})`}</span>
            {task.project_name && <span data-project-label="" className="max-w-full truncate">{task.project_name}</span>}
          </span>
          {task.unseen && (
            <span data-unseen="" className="inline-flex items-center gap-1 text-[11px] leading-tight text-muted-foreground">
              <span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-primary" />
              {tx("未读", "Unread")}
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
                  {busy === "delete" ? tx("删除中…", "Deleting…") : tx("确认", "Confirm")}
                </button>
                <button
                  type="button"
                  disabled={busy !== null}
                  onClick={() => { setConfirmingDelete(false); setActionError(null); }}
                  className="rounded-md px-1.5 py-0.5 text-[11px] text-muted-foreground hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-45"
                >
                  {tx("取消", "Cancel")}
                </button>
              </>
            ) : (
              <>
                {canArchive && (
                  <button
                    type="button"
                    disabled={busy !== null}
                    onClick={() => void runArchive()}
                    aria-label={tx(`归档任务 ${title}`, `Archive task ${title}`)}
                    title={tx("归档任务", "Archive task")}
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
                    aria-label={tx(`删除任务 ${title}`, `Delete task ${title}`)}
                    title={task.status === "draft" ? tx("删除草稿", "Delete draft") : tx("删除任务", "Delete task")}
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
      {agentsExpanded && (
        <TaskAgentsTree
          taskId={task.task_id}
          expanded={agentsExpanded}
          taskStatusHint={task.status}
          isCurrentTask={current}
          selectedLiveWorkerDispatchId={selectedLiveWorkerDispatchId}
          selectedTaskAgentId={selectedTaskAgentId}
          activeSnapshot={activeTaskAgentsSnapshot}
          onSelectCoordinator={onSelectCoordinator ?? (() => onActivate())}
          onSelectLiveWorker={onSelectLiveWorker}
          onSelectStepAgent={onSelectStepAgent}
        />
      )}
    </div>
  );
}
