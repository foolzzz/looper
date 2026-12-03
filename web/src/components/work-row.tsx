import { type MouseEvent } from "react";
import { taskTitle, type WorkTask } from "@/lib/work";

const ROW = "flex w-full flex-wrap items-center gap-x-2 gap-y-1 rounded-md px-3 py-2 text-left text-sm transition-colors duration-150 motion-reduce:transition-none pointer-coarse:min-h-11 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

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
}: {
  task: WorkTask;
  current: boolean;
  onActivate: () => void;
}) {
  const status = task.needs_you && task.waiting_gates > 0
    ? TASK_STATUS.waiting_user : TASK_STATUS[task.status] ?? { label: task.status, color: "bg-muted-foreground" };
  const question = task.gate_question?.trim() ?? "";
  return (
    <a
      href={`#work/task/${encodeURIComponent(task.task_id)}`}
      aria-current={current ? "page" : undefined}
      onClick={(event) => {
        if (!isPlainClick(event)) return;
        event.preventDefault();
        onActivate();
      }}
      className={`${ROW} ${current ? "bg-primary/10 text-primary" : "hover:bg-accent"}`}
    >
      <span data-task-title="" className="w-full min-w-0 truncate text-left font-medium">{taskTitle(task.title, task.created_at, task.task_id)}</span>
      {question && (
        <span data-gate-question="" title={question} className="w-full min-w-0 truncate text-left text-xs text-muted-foreground">{question}</span>
      )}
      <span className="inline-flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-1 text-xs text-muted-foreground">
        <span aria-hidden="true" className={`h-2 w-2 shrink-0 rounded-full ${status.color}`} />
        <span>{status.label}{task.waiting_gates > 0 && ` (${task.waiting_gates})`}</span>
        {task.project_name && <span data-project-label="" className="max-w-full truncate">{task.project_name}</span>}
      </span>
      {task.unseen && (
        <span data-unseen="" className="inline-flex items-center gap-1 text-xs">
          <span aria-hidden="true" className="h-2 w-2 rounded-full bg-primary" />
          未读
        </span>
      )}
    </a>
  );
}
