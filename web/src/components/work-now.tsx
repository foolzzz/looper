import { TaskGates } from "@/components/task-gates";
import type { TaskDetail, TaskStep, TaskWait, UserGate } from "@/lib/api";
import { isActiveTask } from "@/lib/api";
import { gateWaitsOn, isGateShown, isGateWaiting } from "@/lib/gates";
import { formatWhen } from "@/lib/work";
import type { WorkPaneMessage } from "./work-conversation";

/** What the work column says is happening, from the task detail the page already loaded. */
export interface NowCopy {
  state: string;
  conclusion: string;
  /** An open gate, or a discussion whose turn is the user's. */
  needsYou: boolean;
}

const OPEN_WAIT = new Set<TaskWait["state"]>(["waiting", "timed_out", "cancel_requested"]);
const RUNNING_STEP = new Set(["dispatched", "deciding", "completed"]);
const UNSTARTED = new Set(["draft", "init", "pending", "queued"]);

function text(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function stepSummary(step: TaskStep): string {
  const result = step.result;
  if (!result) return "";
  return text(result.summary) || text(result.verify_summary) || text(result.error);
}

/** The last work step's result summary, else the Planner's last message, else the task result. */
export function nowConclusion(task: TaskDetail, messages: WorkPaneMessage[]): string {
  const works = (task.steps ?? []).filter((step) => step.kind === "work").sort((a, b) => a.step_index - b.step_index);
  for (let i = works.length - 1; i >= 0; i -= 1) {
    const summary = stepSummary(works[i]);
    if (summary) return summary;
  }
  const planner = [...messages].reverse().find((message) => message.role === "assistant" && text(message.content));
  if (planner) return text(planner.content);
  const note = task.progress?.[0];
  if (note && text(note.done)) return text(note.done);
  if (note && text(note.now)) return text(note.now);
  if (text(task.result_summary)) return text(task.result_summary);
  return "还没有结论。";
}

function checkClause(wait: TaskWait): string {
  const check = wait.check;
  if (!check) {
    if (wait.due_at) return `到 ${formatWhen(wait.due_at)}`;
    if (wait.every_seconds) {
      const seconds = wait.every_seconds;
      if (seconds % 86400 === 0) return `每 ${seconds / 86400} 天`;
      if (seconds % 3600 === 0) return `每 ${seconds / 3600} 小时`;
      if (seconds % 60 === 0) return `每 ${seconds / 60} 分钟`;
      return `每 ${seconds} 秒`;
    }
    return "仅按时间";
  }
  if (check.type === "command") return `命令 ${check.command} 成功`;
  const ready = { head_changed: "分支有新提交", checks_finished: "检查结束", new_comments: "有新评论" } as const;
  return `GitHub PR ${check.repo}#${check.number} ${ready[check.ready_when]}`;
}

const WAIT_RESULT: Record<NonNullable<TaskWait["last_result"]>, string> = {
  ready: "已满足",
  not_ready: "尚未满足",
  error: "出错",
};

function waitSentence(wait: TaskWait): string {
  const result = wait.last_result ? WAIT_RESULT[wait.last_result] : "尚无结果";
  const error = wait.last_result === "error" && wait.last_error ? `（${wait.last_error}）` : "";
  const last = wait.last_checked_at ? `${formatWhen(wait.last_checked_at)}，结果${result}${error}` : "尚未检查";
  const next = wait.next_check_at ? formatWhen(wait.next_check_at) : "没有安排";
  const why = wait.state === "timed_out" ? "已超时，仍在等规划助手处理" : wait.state === "cancel_requested" ? "已请求取消" : "直到" + checkClause(wait);
  return `正在等待「${wait.step}」：${wait.topic}，${why}，上次检查 ${last}，下次检查 ${next}`;
}

function userGate(task: TaskDetail): UserGate | undefined {
  const active = isActiveTask(task);
  return (task.gates ?? []).find((gate) => isGateShown(gate) && isGateWaiting(gate) && gateWaitsOn(gate, active) === "user");
}

/** One sentence of the task's current wait, from fields the task detail already carries. */
export function nowState(task: TaskDetail): string {
  if (task.network_pause) {
    const pause = task.network_pause;
    return `任务因网络暂停，直到 ${formatWhen(pause.deadline) || pause.deadline}，原因：${pause.reason}`;
  }
  const yours = userGate(task);
  if (yours) {
    const question = yours.agenda.find((item) => item.status === "open")?.question;
    return question ? `正在等你回复关卡「${yours.step}」：${question}` : `正在等你回复关卡「${yours.step}」：${yours.topic}`;
  }
  const active = isActiveTask(task);
  const planner = (task.gates ?? []).find((gate) => isGateWaiting(gate) && gateWaitsOn(gate, active) === "planner");
  if (planner) return `正在等规划助手回复关卡「${planner.step}」：${planner.topic}`;
  const wait = (task.waits ?? []).find((item) => OPEN_WAIT.has(item.state))
    ?? ((task.status === "waiting" || task.phase === "waiting")
      ? (task.waits ?? []).find((item) => item.state === "ready")
      : undefined);
  if (wait) return waitSentence(wait);
  if (task.status === "failed") return `任务失败：${text(task.error) || text(task.result_summary) || "没有错误说明"}`;
  if (task.status === "completed") return text(task.result_summary) ? `任务已完成：${text(task.result_summary)}` : "任务已完成";
  if (task.status === "stopped") return "任务已停止";
  if (task.status === "cancelled") return "任务已取消";
  if (task.status === "waiting_user") return "任务在等你回复，但没有待答关卡";
  const steps = task.steps ?? [];
  if (UNSTARTED.has(task.status) && steps.length === 0) return "任务尚未开始";
  const running = steps.find((step) => RUNNING_STEP.has(step.status));
  const now = text(task.progress?.[0]?.now);
  const phase = text(task.phase) || text(task.status);
  if (running && now) return `正在执行步骤「${running.step_key}」：${now}`;
  if (running) return `正在执行步骤「${running.step_key}」，阶段 ${phase}`;
  if (now) return `正在进行：${now}`;
  if (task.status === "waiting" || task.phase === "waiting") return `任务在等待，阶段 ${phase}`;
  if (phase) return `任务进行中，阶段 ${phase}`;
  return "还没有状态";
}

export function nowCopy(task: TaskDetail, messages: WorkPaneMessage[]): NowCopy {
  const gates = (task.gates ?? []).filter(isGateShown);
  return {
    state: nowState(task),
    conclusion: nowConclusion(task, messages),
    needsYou: gates.some((gate) => isGateWaiting(gate) && gateWaitsOn(gate, isActiveTask(task)) === "user"),
  };
}

/** The fixed "现在" block. An open gate reuses TaskGates; it is not mounted anywhere else. */
export function WorkNow({ task, messages, onGateChanged }: {
  task: TaskDetail;
  messages: WorkPaneMessage[];
  onGateChanged?: (gate: UserGate) => void;
}) {
  const copy = nowCopy(task, messages);
  const shown = (task.gates ?? []).filter(isGateShown);
  const waiting = shown.some(isGateWaiting);
  return (
    <section aria-label="现在" data-now="" className="max-h-[50dvh] space-y-2 overflow-y-auto py-3">
      <h2 className="text-sm font-semibold">现在</h2>
      <p data-now-state className="text-sm [overflow-wrap:anywhere]">{copy.state}</p>
      <h3 className="text-xs font-medium text-muted-foreground">最新结论</h3>
      <p data-now-conclusion className="whitespace-pre-wrap text-sm [overflow-wrap:anywhere]">{copy.conclusion}</p>
      <h3 className="text-xs font-medium text-muted-foreground">需要你做什么</h3>
      {/* One TaskGates for the whole life of the block, so a reply still being typed survives the gate closing. */}
      {shown.length > 0 && onGateChanged && (
        <TaskGates key="now-gates" task={task} onChanged={onGateChanged} language="zh-CN" />
      )}
      {!waiting && <p data-now-idle>不需要你操作</p>}
    </section>
  );
}
