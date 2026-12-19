import { useState } from "react";
import { Download } from "lucide-react";
import { Markdown } from "@/components/markdown";
import { TaskGates } from "@/components/task-gates";
import { Button } from "@/components/ui/button";
import type { TaskDetail, TaskStep, TaskWait, UserGate } from "@/lib/api";
import { isActiveTask } from "@/lib/api";
import type { LiveWorkerSummary } from "@/lib/api-live-workers";
import { useWorkLocale, type Locale } from "@/lib/i18n";
import { gateWaitsOn, isGateShown, isGateWaiting } from "@/lib/gates";
import { downloadResultMarkdown, fileDeliveryDegradationText, fullResultMarkdown } from "@/lib/result-file";
import { cn } from "@/lib/utils";
import { formatWhen } from "@/lib/work";
import type { WorkPaneMessage } from "./work-conversation";

/** What the work column says is happening, from the task detail the page already loaded. */
export interface NowCopy {
  state: string;
  conclusion: string;
  /** An open gate, or a discussion whose turn is the user's. */
  needsYou: boolean;
  /** The wait's full last_error, when the sentence is that wait. Empty otherwise. */
  errorDetail: string;
}

const ERROR_LINE = 80;
const STACK_LINE = /^(?:traceback \(most recent call last\):|stack trace:|caused by:|\s*at\s+.+\(.+:\d+|file ".+", line \d+)/i;

/** First plain line of a wait error, bounded. A stack trace is not the line the sentence shows. */
function plainError(raw: string): { short: string; full: string } | null {
  const full = raw.replace(/\r\n/g, "\n").trim();
  if (!full) return null;
  const lines = full.split("\n").map((line) => line.trim()).filter((line) => line.length > 0);
  const plain = lines.find((line) => !STACK_LINE.test(line));
  if (!plain) return { short: "", full };
  const short = plain.length > ERROR_LINE ? `${plain.slice(0, ERROR_LINE)}…` : plain;
  return { short, full };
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

function scopedTaskWorkers(task: TaskDetail, liveWorkers?: LiveWorkerSummary[]): LiveWorkerSummary[] {
  if (!liveWorkers || liveWorkers.length === 0) return [];
  return liveWorkers.filter((w) => !w.task_id || w.task_id === task.task_id);
}

function employeeWorkerSummary(liveWorkers: LiveWorkerSummary[], locale: Locale): string {
  if (liveWorkers.length === 0) return "";
  let running = 0;
  let stopping = 0;
  let succeeded = 0;
  let failed = 0;
  let idle = 0;
  let released = 0;
  for (const w of liveWorkers) {
    if (w.state === "starting" || w.state === "working") running += 1;
    else if (w.state === "stopping") stopping += 1;
    else if (w.state === "failed" || w.last_outcome === "failed") failed += 1;
    else if (w.last_outcome === "succeeded") succeeded += 1;
    else if (w.state === "released") released += 1;
    else if (w.state === "idle") idle += 1;
  }
  const parts: string[] = [];
  const en = locale === "en";
  if (running > 0) parts.push(en ? `${running} running` : `${running} 位运行中`);
  if (stopping > 0) parts.push(en ? `${stopping} stopping` : `${stopping} 位停止中`);
  if (succeeded > 0) parts.push(en ? `${succeeded} completed` : `${succeeded} 位已完成`);
  if (failed > 0) parts.push(en ? `${failed} failed` : `${failed} 位失败`);
  if (released > 0) parts.push(en ? `${released} released` : `${released} 位已释放`);
  if (idle > 0) parts.push(en ? `${idle} idle` : `${idle} 位待命`);
  return parts.join(" · ");
}

function employeeWorkerConclusion(task: TaskDetail, liveWorkers: LiveWorkerSummary[], locale: Locale): string {
  if (liveWorkers.length === 0) return "";
  const parseTs = (iso?: string | null) => {
    const ms = Date.parse(iso || "");
    return Number.isFinite(ms) ? ms : 0;
  };
  const withSummary = [...liveWorkers]
    .filter((w) => text(w.last_summary))
    .sort((a, b) => parseTs(b.updated_at) - parseTs(a.updated_at));
  const preferred = task.status === "failed"
    ? (withSummary.find((w) => w.state === "failed" || w.last_outcome === "failed") ?? withSummary[0])
    : (withSummary.find((w) => w.last_outcome === "succeeded") ?? withSummary[0]);
  if (!preferred) return "";
  const sep = locale === "en" ? ": " : "：";
  return `@${preferred.seat_key}${sep}${text(preferred.last_summary)}`;
}

/** The last work step's result summary, else the Planner's last message, else the task result. */
export function nowConclusion(
  task: TaskDetail,
  messages: WorkPaneMessage[],
  liveWorkers?: LiveWorkerSummary[],
  locale: Locale = "zh",
): string {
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
  const workerNote = employeeWorkerConclusion(task, scopedTaskWorkers(task, liveWorkers), locale);
  if (workerNote) return workerNote;
  return locale === "en" ? "No conclusion yet." : "还没有结论。";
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

function waitSentence(wait: TaskWait): { sentence: string; errorDetail: string } {
  const result = wait.last_result ? WAIT_RESULT[wait.last_result] : "尚无结果";
  const plain = wait.last_result === "error" && wait.last_error ? plainError(wait.last_error) : null;
  const error = plain?.short ? `（${plain.short}）` : "";
  const last = wait.last_checked_at ? `${formatWhen(wait.last_checked_at)}，结果${result}${error}` : "尚未检查";
  const next = wait.next_check_at ? formatWhen(wait.next_check_at) : "没有安排";
  const why = wait.state === "timed_out" ? "已超时，仍在等规划助手处理" : wait.state === "cancel_requested" ? "已请求取消" : "直到" + checkClause(wait);
  return {
    sentence: `正在等待「${wait.step}」：${wait.topic}，${why}，上次检查 ${last}，下次检查 ${next}`,
    errorDetail: plain?.full ?? "",
  };
}

function userGate(task: TaskDetail): UserGate | undefined {
  const active = isActiveTask(task);
  return (task.gates ?? []).find((gate) => isGateShown(gate) && isGateWaiting(gate) && gateWaitsOn(gate, active) === "user");
}

function described(
  task: TaskDetail,
  liveWorkers?: LiveWorkerSummary[],
  locale: Locale = "zh",
): { state: string; errorDetail: string } {
  const scoped = scopedTaskWorkers(task, liveWorkers);
  const workerCounts = employeeWorkerSummary(scoped, locale);
  const isEmployee = task.coordinator_mode === "employee" || scoped.length > 0;
  const en = locale === "en";
  if (task.network_pause) {
    const pause = task.network_pause;
    return { state: `任务因网络暂停，直到 ${formatWhen(pause.deadline) || pause.deadline}，原因：${pause.reason}`, errorDetail: "" };
  }
  const yours = userGate(task);
  if (yours) {
    const question = yours.agenda.find((item) => item.status === "open")?.question;
    const state = question ? `正在等你回复关卡「${yours.step}」：${question}` : `正在等你回复关卡「${yours.step}」：${yours.topic}`;
    return { state, errorDetail: "" };
  }
  const active = isActiveTask(task);
  const planner = (task.gates ?? []).find((gate) => isGateWaiting(gate) && gateWaitsOn(gate, active) === "planner");
  if (planner) return { state: `正在等规划助手回复关卡「${planner.step}」：${planner.topic}`, errorDetail: "" };
  const wait = (task.waits ?? []).find((item) => OPEN_WAIT.has(item.state))
    ?? ((task.status === "waiting" || task.phase === "waiting")
      ? (task.waits ?? []).find((item) => item.state === "ready")
      : undefined);
  if (wait) {
    const spoken = waitSentence(wait);
    return { state: spoken.sentence, errorDetail: spoken.errorDetail };
  }
  if (task.status === "failed") return { state: `任务失败：${text(task.error) || text(task.result_summary) || "没有错误说明"}`, errorDetail: "" };
  if (task.status === "completed") return { state: text(task.result_summary) ? `任务已完成：${text(task.result_summary)}` : "任务已完成", errorDetail: "" };
  if (task.status === "stopped") {
    if (workerCounts) {
      return { state: en ? `Task stopped (${workerCounts})` : `任务已停止（${workerCounts}）`, errorDetail: "" };
    }
    return { state: en ? "Task stopped" : "任务已停止", errorDetail: "" };
  }
  if (task.status === "cancelled") return { state: "任务已取消", errorDetail: "" };
  if (task.status === "waiting_user") return { state: "任务在等你回复，但没有待答关卡", errorDetail: "" };
  const steps = task.steps ?? [];
  if (UNSTARTED.has(task.status) && steps.length === 0) return { state: "任务尚未开始", errorDetail: "" };
  const running = steps.find((step) => RUNNING_STEP.has(step.status));
  const now = text(task.progress?.[0]?.now);
  const phase = text(task.phase) || text(task.status);
  if (running && now) return { state: `正在执行步骤「${running.step_key}」：${now}`, errorDetail: "" };
  if (running) return { state: `正在执行步骤「${running.step_key}」，阶段 ${phase}`, errorDetail: "" };
  if (now) return { state: `正在进行：${now}`, errorDetail: "" };
  if (isEmployee && steps.length === 0) {
    return {
      state: workerCounts
        ? (en ? `Digital employees collaborating: ${workerCounts}` : `数字员工协作中：${workerCounts}`)
        : (en ? "Digital employee coordinating" : "数字员工协作进行中"),
      errorDetail: "",
    };
  }
  if (task.status === "waiting" || task.phase === "waiting") return { state: `任务在等待，阶段 ${phase}`, errorDetail: "" };
  if (phase) return { state: `任务进行中，阶段 ${phase}`, errorDetail: "" };
  return { state: "还没有状态", errorDetail: "" };
}

export function nowCopy(
  task: TaskDetail,
  messages: WorkPaneMessage[],
  liveWorkers?: LiveWorkerSummary[],
  locale: Locale = "zh",
): NowCopy {
  const gates = (task.gates ?? []).filter(isGateShown);
  const describedState = described(task, liveWorkers, locale);
  return {
    state: describedState.state,
    conclusion: nowConclusion(task, messages, liveWorkers, locale),
    needsYou: gates.some((gate) => isGateWaiting(gate) && gateWaitsOn(gate, isActiveTask(task)) === "user"),
    errorDetail: describedState.errorDetail,
  };
}

/** The fixed "现在" block. An open gate reuses TaskGates; it is not mounted anywhere else. */
export function WorkNow({ task, messages, onGateChanged, liveWorkers }: {
  task: TaskDetail;
  messages: WorkPaneMessage[];
  onGateChanged?: (gate: UserGate) => void;
  liveWorkers?: LiveWorkerSummary[];
}) {
  const { locale } = useWorkLocale();
  const copy = nowCopy(task, messages, liveWorkers, locale);
  const shown = (task.gates ?? []).filter(isGateShown);
  const waiting = shown.some(isGateWaiting);
  const closedCount = shown.filter((gate) => !isGateWaiting(gate)).length;
  const fullResult = fullResultMarkdown(task);
  const fileNotice = fileDeliveryDegradationText(task.delivery);
  const [open, setOpen] = useState(false);
  const [showResolvedGates, setShowResolvedGates] = useState(false);
  const [hasUnsentDraft, setHasUnsentDraft] = useState(false);
  const showGatesBlock = waiting || open || showResolvedGates || hasUnsentDraft;
  // Default collapsed into a compact bar across all widths so the conversation keeps vertical space.
  // Open gates stay outside the collapsible narrative and uncapped so the question and answer box are never clipped.
  return (
    <section aria-label="现在" data-now="" className="space-y-2 py-2">
      <div className="flex items-center gap-2">
        <h2 className="shrink-0 text-xs font-semibold text-muted-foreground">现在</h2>
        {!open && (
          <div
            data-now-state
            title={copy.state}
            className="min-w-0 flex-1 max-h-6 overflow-hidden text-sm [overflow-wrap:anywhere] line-clamp-1"
          >
            <Markdown>{copy.state}</Markdown>
          </div>
        )}
        <div className="ml-auto flex shrink-0 items-center gap-1.5">
          {!waiting && !open && closedCount > 0 && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              data-now-resolved-gates=""
              aria-expanded={showResolvedGates}
              onClick={() => setShowResolvedGates((value) => !value)}
              className={cn(
                "h-7 shrink-0 px-2 text-xs",
                showResolvedGates
                  ? "bg-accent text-foreground"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              已处理 {closedCount} 个关卡
            </Button>
          )}
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="shrink-0"
            aria-expanded={open}
            onClick={() => setOpen((value) => !value)}
          >
            {open ? "收起" : "展开"}
          </Button>
        </div>
      </div>
      {open && (
        <div
          data-now-state
          title={copy.state}
          className="max-h-[24dvh] overflow-y-auto text-sm [overflow-wrap:anywhere]"
        >
          <Markdown>{copy.state}</Markdown>
        </div>
      )}
      {copy.errorDetail && (
        <details data-now-error className="text-sm">
          <summary className="min-h-11 cursor-pointer py-2 text-muted-foreground focus-visible:ring-2 focus-visible:ring-ring">详情</summary>
          <p className="whitespace-pre-wrap [overflow-wrap:anywhere]">{copy.errorDetail}</p>
        </details>
      )}
      <div
        data-now-extra
        className={cn("space-y-1.5 border-t border-border pt-2 max-h-[30dvh] overflow-y-auto", !open && "hidden")}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-xs font-medium text-muted-foreground">最新结论</h3>
          {fullResult && (
            <Button
              type="button"
              size="sm"
              variant="outline"
              className="pointer-coarse:min-h-11"
              onClick={() => downloadResultMarkdown(task)}
            >
              <Download className="mr-1.5 h-3.5 w-3.5" />
              下载完整结果 (.md)
            </Button>
          )}
        </div>
        {fileNotice && (
          <p role="status" data-now-file-notice className="text-xs text-warning">
            {fileNotice}
          </p>
        )}
        <div data-now-conclusion className="text-sm [overflow-wrap:anywhere]">
          <Markdown>{copy.conclusion}</Markdown>
        </div>
      </div>
      {(waiting || open) ? (
        <h3 className="text-xs font-medium text-muted-foreground">需要你做什么</h3>
      ) : (
        showResolvedGates && closedCount > 0 && (
          <h3 className="text-xs font-medium text-muted-foreground">已处理关卡（{closedCount}）</h3>
        )
      )}
      {/* One TaskGates for the whole life of the block, so a reply still being typed survives the gate closing. */}
      {shown.length > 0 && onGateChanged && (
        <div data-now-gates-wrap="" className={cn(!showGatesBlock && "hidden")}>
          <TaskGates
            key="now-gates"
            task={task}
            onChanged={onGateChanged}
            language="zh-CN"
            compactClosed
            onDraftPresenceChange={setHasUnsentDraft}
          />
        </div>
      )}
      {!waiting && <p data-now-idle className={cn("text-xs text-muted-foreground", !open && "hidden")}>不需要你操作</p>}
    </section>
  );
}
