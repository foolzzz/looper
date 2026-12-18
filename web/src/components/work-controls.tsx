import { useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { deleteTask, startReadyTask, startTask, stopTask, type TaskDetail } from "@/lib/api";
import { useWorkLocale } from "@/lib/i18n";
import { startRealtimeTopic } from "@/lib/polling";
import { errorText } from "@/lib/use-action";
import { callV1, V1Error } from "@/lib/v1";
import { isMissingOperation } from "@/lib/work";

const ACTIVE = new Set(["assigned", "running", "planning", "executing", "verifying", "stopping", "waiting_user", "awaiting_budget", "waiting", "pending"]);
const TERMINAL = new Set(["completed", "failed", "stopped", "cancelled"]);
const RESTARTABLE = new Set(["failed", "stopped", "cancelled"]);
const DELETABLE = new Set(["draft", "init", "completed", "failed", "stopped", "cancelled"]);
type Action = "start" | "stop" | "done";
export type WorkControlResult = { phase: "idle" | "requesting" | "accepted" | "settled" | "error"; message?: string; warning?: string };
type Request = { action: Action; before: TaskDetail; controller: AbortController; terminal?: string; reads: number; warning?: string; rejected?: boolean };
type Props = {
  task: TaskDetail;
  disabled?: boolean;
  compact?: boolean;
  onRefresh: (signal?: AbortSignal) => Promise<TaskDetail | undefined>;
  onResult?: (result: WorkControlResult) => void;
  onDeleted?: () => void;
};

/** Only mounted within the Work gate. Task identity owns the request and aborts all readback on a switch. */
export function WorkControls(props: Props) {
  return <Controls key={props.task.task_id} {...props} />;
}

function Controls({ task, onRefresh, onResult, onDeleted, disabled }: Props) {
  const { tx } = useWorkLocale();
  const [result, setResult] = useState<WorkControlResult>({ phase: "idle" });
  const [unavailable, setUnavailable] = useState<Action | null>(null);
  const [confirmingDelete, setConfirmingDelete] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const request = useRef<Request | null>(null);
  const reading = useRef(false);
  const live = useRef(true);
  const refresh = useRef(onRefresh);
  refresh.current = onRefresh;
  useEffect(() => {
    live.current = true;
    return () => { live.current = false; request.current?.controller.abort(); request.current = null; };
  }, []);
  useEffect(() => { onResult?.(result); }, [result, onResult]);
  const owns = (pending: Request) => live.current && request.current === pending && !pending.controller.signal.aborted;

  const read = async (pending: Request): Promise<boolean> => {
    if (!owns(pending) || reading.current) return false;
    reading.current = true;
    try {
      const current = await refresh.current(pending.controller.signal);
      if (!owns(pending)) return true;
      // Another shared read can supersede this one. It is never evidence for this operation.
      if (!current) return false;
      if (current.task_id !== task.task_id) throw new Error(tx("任务详情与当前任务不匹配，请刷新", "Task details do not match current task; please refresh"));
      if (pending.rejected) {
        request.current = null;
        setResult(current => ({ ...current, phase: "idle" }));
        return true;
      }
      let confirmed = pending.action === "done" ? current.status === "completed"
        : pending.action === "stop" ? TERMINAL.has(current.status) : ACTIVE.has(current.status) && current.status !== "stopping";
      if (pending.action === "start" && TERMINAL.has(current.status)) {
        // Same algorithm as the old detail: aggregate run counts alone do not identify a new attempt.
        const endChanged = current.attempt_ended_at != null && current.attempt_ended_at !== pending.before.attempt_ended_at;
        const changed = current.status !== pending.before.status || endChanged;
        const settled = endChanged || !current.cost?.running;
        const snapshot = JSON.stringify([current.status, current.attempt_ended_at, current.cost?.runs]);
        confirmed = changed && settled && pending.terminal === snapshot;
        pending.terminal = changed && settled ? snapshot : undefined;
      } else pending.terminal = undefined;
      if (confirmed) {
        request.current = null;
        setResult({ phase: "settled", warning: pending.warning,
          message: current.status === "failed" ? current.error || current.result_summary || tx("后台任务失败", "Background task failed") : undefined });
        return true;
      }
      if (++pending.reads >= 15) {
        setResult({ phase: "error", message: tx("尚未读到本次操作的真实状态", "Could not read back the updated task status yet"), warning: pending.warning });
        return true;
      }
      return false;
    } catch (err) {
      if (owns(pending)) {
        pending.terminal = undefined;
        setResult({ phase: "error", message: errorText(err), warning: pending.warning });
      }
      return true;
    } finally { reading.current = false; }
  };

  useEffect(() => {
    const pending = request.current;
    if (result.phase !== "accepted" || !pending) return;
    // The page owns detail/cache updates; this bounded observer only requests that shared refresh.
    return startRealtimeTopic(["task.changed", "task.activity"], () => read(pending), {
      fallbackPollMs: 2000,
      filter: (_topic, data) => !data.task_id || data.task_id === task.task_id,
    });
  }, [result.phase]);

  const run = async (action: Action) => {
    if (disabled || request.current) return; // Synchronous lock, before React disables the controls.
    const pending: Request = { action, before: task, controller: new AbortController(), reads: 0, rejected: true };
    request.current = pending;
    setResult({ phase: "requesting" });
    try {
      // Freeze a fresh baseline before the write: a late Stop must not look like the new attempt.
      const before = await refresh.current(pending.controller.signal);
      if (!owns(pending)) return;
      if (!before || before.task_id !== task.task_id) throw new Error(tx("未能读取操作前的任务状态", "Could not read task status before applying action"));
      pending.before = before;
      if (action === "start") {
        if (before.status === "draft" && (!before.requirement?.trim() || !before.work_dir?.trim()))
          throw new Error(tx("草稿需要非空需求和有效目录", "Draft requires a non-empty requirement and valid directory"));
        if (before.status !== "init" && before.status !== "draft" && !RESTARTABLE.has(before.status))
          throw new Error(tx("任务状态已变化，请重新读取", "Task status changed; please reload"));
        pending.rejected = false;
        if (RESTARTABLE.has(before.status)) await startTask(task.task_id, { startOver: false });
        else await startReadyTask(task.task_id);
      } else if (action === "stop") {
        if (!ACTIVE.has(before.status)) throw new Error(tx("任务状态已变化，请重新读取", "Task status changed; please reload"));
        pending.rejected = false;
        await stopTask(task.task_id);
      } else {
        if (ACTIVE.has(before.status)) throw new Error(tx("请先停止后台任务或等待结束", "Stop the running task or wait for it to finish first"));
        if (before.status !== "init" && before.status !== "draft" && before.status !== "completed" && !RESTARTABLE.has(before.status))
          throw new Error(tx("未知任务状态，控制暂不可用", "Unknown task status; controls unavailable"));
        pending.rejected = false;
        const done = await callV1<{ task_id: string; status: string; changed: boolean; warning: string | null }>(
          "/api/v1/tasks/done", { task_id: task.task_id });
        if (done.status === "needs_confirmation") throw new V1Error(202, "unavailable", "impact" in done ? done.impact : tx("需要确认", "Confirmation required"));
        if (!("task_id" in done) || done.task_id !== task.task_id || done.status !== "completed") throw new Error(tx("完成操作未返回有效结果", "Complete action did not return a valid result"));
        pending.warning = done.warning ?? undefined;
      }
      if (owns(pending)) setResult({ phase: "accepted", warning: pending.warning });
    } catch (err) {
      if (!owns(pending)) return;
      // A 4xx rejection is safe to unlock after a fresh read. Network/202 remain uncertain: never repeat the write.
      pending.rejected ||= err instanceof V1Error && err.status >= 400 && err.status < 500;
      if (isMissingOperation(err)) setUnavailable(action);
      setResult({ phase: "error", message: err instanceof V1Error && err.status === 409
        ? action === "start" && pending.before.status === "draft"
          ? tx(`此服务器尚未提供草稿开始入口：${errorText(err)}`, `This server does not support starting drafts yet: ${errorText(err)}`)
          : tx(`${errorText(err)}。请先停止这一轮，再重新读取任务状态。`, `${errorText(err)}. Stop the current run first, then reload task status.`)
        : errorText(err) });
    }
  };
  const retryRead = () => {
    const pending = request.current;
    if (!pending || reading.current) return;
    pending.reads = 0;
    void read(pending);
  };
  const startable = task.status === "init" || task.status === "draft" || RESTARTABLE.has(task.status);
  const canDelete = DELETABLE.has(task.status);
  const blocked = disabled || deleting || result.phase === "requesting" || result.phase === "accepted" || result.phase === "error";
  const draftReason = task.status === "draft"
    ? !task.requirement?.trim()
      ? tx("请先填写需求", "Add a requirement first")
      : !task.work_dir?.trim()
        ? tx("请先选择有效目录", "Select a valid working directory first")
        : ""
    : "";
  const startUnavailable = unavailable === "start"
    ? task.status === "draft"
      ? tx("此服务器尚未提供草稿开始入口", "This server does not support starting drafts yet")
      : tx("开始暂不可用", "Start unavailable")
    : "";
  const showStart = startable && !draftReason;

  const runDelete = async () => {
    if (deleting || blocked) return;
    setDeleting(true);
    setDeleteError(null);
    try {
      await deleteTask(task.task_id);
      if (!live.current) return;
      setConfirmingDelete(false);
      onDeleted?.();
    } catch (err) {
      if (live.current) setDeleteError(errorText(err));
    } finally {
      if (live.current) setDeleting(false);
    }
  };

  return <section aria-labelledby="work-controls-title" className="min-w-0 p-4">
    <h2 id="work-controls-title" className="text-sm font-semibold">{tx("任务控制", "Task controls")}</h2>
    <div data-work-actions className="mt-2 flex flex-wrap gap-2">
      {showStart && <Button variant="outline" disabled={blocked || !!startUnavailable} aria-describedby="work-start-reason" onClick={() => void run("start")}>
        {RESTARTABLE.has(task.status) ? tx("继续后台任务", "Resume task") : tx("开始", "Start")}
      </Button>}
      {startable && <Button variant="outline" disabled={blocked || unavailable === "done"} onClick={() => void run("done")}>{tx("完成", "Complete")}</Button>}
      {canDelete && (
        confirmingDelete ? (
          <>
            <Button variant="destructive" size="sm" disabled={blocked} onClick={() => void runDelete()}>
              {deleting ? tx("删除中…", "Deleting…") : tx("确认删除", "Confirm delete")}
            </Button>
            <Button variant="outline" size="sm" disabled={deleting} onClick={() => { setConfirmingDelete(false); setDeleteError(null); }}>
              {tx("取消", "Cancel")}
            </Button>
          </>
        ) : (
          <Button
            variant="outline"
            disabled={blocked}
            onClick={() => {
              if (task.status === "draft") {
                void runDelete();
              } else {
                setDeleteError(null);
                setConfirmingDelete(true);
              }
            }}
          >
            {tx("删除任务", "Delete task")}
          </Button>
        )
      )}
    </div>
    {deleteError && <p role="alert" className="mt-2 break-words text-sm text-destructive">{deleteError}</p>}
    {ACTIVE.has(task.status) && <div data-work-stop className="mt-3 border-t border-border pt-3">
      <Button variant="destructive" disabled={blocked || unavailable === "stop"} onClick={() => void run("stop")}>{tx("停止后台任务", "Stop task")}</Button>
    </div>}
    <p id="work-start-reason" className="mt-2 text-xs text-muted-foreground">{draftReason || startUnavailable}</p>
    {unavailable === "done" && <p className="mt-2 text-xs text-muted-foreground">{tx("完成暂不可用", "Complete unavailable")}</p>}
    {unavailable === "stop" && <p className="mt-2 text-xs text-muted-foreground">{tx("停止后台任务暂不可用", "Stop task unavailable")}</p>}
    {!startable && !ACTIVE.has(task.status) && task.status !== "completed" && <p className="mt-2 text-xs text-muted-foreground">{tx("未知任务状态，控制暂不可用", "Unknown task status; controls unavailable")}</p>}
    {result.phase !== "idle" && <p role="status" className="mt-2 text-sm">
      {result.phase === "requesting"
        ? tx("正在请求 · 操作尚未确认", "Sending request · Not confirmed yet")
        : result.phase === "accepted"
          ? tx("服务器已接受 · 操作尚未确认", "Accepted by server · Waiting for confirmation")
          : result.phase === "settled"
            ? tx("操作已确认", "Confirmed")
            : tx("操作尚未确认", "Not confirmed")}
    </p>}
    {result.message && <p role="alert" className="mt-2 break-words text-sm text-destructive">{result.message}</p>}
    {result.warning && <p role="status" className="mt-2 break-words text-sm text-warning">{result.warning}</p>}
    {(result.phase === "accepted" || result.phase === "error") && <Button variant="outline" className="mt-2" onClick={retryRead}>{tx("重新读取", "Reload status")}</Button>}
  </section>;
}
