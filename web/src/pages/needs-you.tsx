import { useCallback, useEffect, useRef, useState } from "react";
import { AlertTriangle, Loader2 } from "lucide-react";
import { ConfirmDialog } from "@/components/confirm-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { endGateDiscussion, postGateMessage, sendChat, startTask, stopTask } from "@/lib/api";
import {
  attentionSettingsGet, fetchAttention, isAttentionOff, type AcknowledgedAttentionItem, type AttentionItem,
  type AttentionKind, type AttentionSection, type AttentionSummary,
} from "@/lib/api-attention";
import { displayText as text, plainName } from "@/lib/attention-display";
import { channelLabel } from "@/lib/chat-channels";
import { sinceText } from "@/lib/gates";
import { startPolling } from "@/lib/polling";
import { waitForTaskInactive } from "@/lib/task-stop-wait";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";
import { callV1, confirmV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";

/** How often the page reads the summary again. */
const REFRESH_MS = 15_000;

const linkClass =
  "rounded-sm hover:underline underline-offset-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

const TITLES: Record<AttentionKind, string> = {
  failure_holds: "运行失败等你处理",
  gates: "Gates waiting for your answer",
  confirmations: "Operations to confirm",
  schedules: "Failing schedules",
  logins: "Logins that fail",
  intents: "Intents 意图",
  ledger: "Ledger items waiting for you",
  deliveries: "Messages that may not have arrived",
  reminders: "未确认送达的提醒",
  cost: "花费等你决定",
  vault_commits: "知识库提交受阻",
  task_manager_refs: "任务管家改了别的分支或标签",
};

/** What to do about a section, said once under its heading. */
const HOW: Partial<Record<AttentionKind, string>> = {
  cost: "在花费设置中提高上限并继续，或停下；也可在私聊回复「继续」或「停」。",
  failure_holds: "在任务页选择已修好重试、交给 Planner 或停止；操作者明确重启任务可清零连续失败计数。",
  gates: "Answer on the task's page, or with /gates in your chat.",
  confirmations: "Reply 确认 in the chat that asked, before it lapses; anything else drops it.",
  intents: "Build or reject each one on the Intents page, or reply 建 / 驳回 with its number in your chat.",
  ledger: "Confirm, close or amend them through the Manager, or with looper ledger on this machine.",
  deliveries: "Looper never sends these again: check the chat, and resend by hand if it is missing.",
  reminders: "在聊天里回复「取消提醒 #编号」移除此项；重新安排时取消旧提醒，再设置新提醒。最多展示 7 天。",
  vault_commits: "提交与工作区已保留。先处理知识库里的未提交改动，再检查并合入保留分支；不会自动覆盖你的改动。",
  task_manager_refs: "先在任务页的对话里看每个分支或标签的恢复命令，处理完后点「标为已处理」；Looper 不会自动恢复。",
};

/** Kinds `attention.ack` accepts. The rest keep their own action and never show 「知道了」. */
const ACKABLE = new Set<AttentionKind>([
  "schedules", "logins", "intents", "ledger", "deliveries", "reminders", "vault_commits",
]);

/** 「知道了」 stops the reminder only. 「拒绝」 rejects the intent. 「完成」 closes the ledger item. */
const ACK_COPY = "「知道了」只停止提醒，这一项本身不变，可以撤销。";
const REJECT_COPY = "「拒绝」把意图标成已驳回：同一诉求 30 天内不再提出。";
const ACK_INTENT_COPY = "只点「知道了」的意图仍是待处理，24 小时后过期。";
const CLOSE_COPY = "「完成」会关闭这条账本事项。";
const DISABLE_COPY = "「停用」会关掉这条日程，它离开这个列表。";
const CHECKED_COPY = "单条投递的「已核对」同样只停止提醒，投递本身不变，可以撤销。";

const ALERTS: Record<string, string> = {
  failures: "failures alert", stale: "no success for too long", deadline: "missed its deadline", overlap: "runs overlap",
  unanswered: "nobody replied, paused automatically",
};
const LEDGER_KINDS: Record<string, string> = { pending: "to-do", decision: "decision to confirm", work_item: "work item" };
const DELIVERY_SOURCES: Record<string, string> = {
  subscription: "Subscription push", intent: "Intent message", task_end: "Task end notice",
  catchup: "Lark catch-up dropped",
  message_stream: "消息流采集/对账需处理",
  message_default_on: "默认开启的消息抽取开始花费",
};

const count = (value: unknown) => (typeof value === "number" ? value : 0);
const plural = (n: number, one: string) => `${n} ${one}${n === 1 ? "" : "s"}`;

/** The second line of an item: what it belongs to and the kind's own facts, in words. */
function details(kind: AttentionKind, item: AttentionItem): { line: string; badges: string[] } {
  const { facts } = item;
  const context = text(item.context);
  const ref = text(item.ref);
  const parts = (...values: (string | null | false | undefined)[]) => values.filter(Boolean).join(" · ");
  switch (kind) {
    case "failure_holds":
      if (facts.kind === "network") {
        return { line: parts(context, text(facts.reason)), badges: ["网络暂停"] };
      }
      return { line: parts(context, `连续失败 ${count(facts.streak)} 次`), badges: [text(facts.kind)] };
    case "gates":
      return { line: parts(context, text(facts.step),
        count(facts.questions) > 0 && plural(count(facts.questions), "open question")), badges: [] };
    case "confirmations": {
      const minutes = Math.max(1, Math.floor(count(facts.expires_in_seconds) / 60));
      return { line: parts(context, `in ${channelLabel(text(facts.channel) || "a chat")}`, `lapses in ${minutes} min`),
        badges: [] };
    }
    case "schedules": {
      const failures = count(facts.failures);
      const alerts = Array.isArray(facts.alerts) ? facts.alerts.map((a) => text(ALERTS[String(a)] ?? String(a))) : [];
      return { line: context, badges: [...(failures > 0 ? [`${plural(failures, "failure")} in a row`] : []), ...alerts] };
    }
    case "logins":
      return { line: parts(text(facts.detail), text(facts.fix) && `To fix: ${text(facts.fix)}`), badges: [] };
    case "intents":
      return { line: parts(ref, context), badges: facts.priority === "urgent" ? ["urgent"] : [] };
    case "ledger":
      return { line: parts(ref, LEDGER_KINDS[text(facts.kind)] ?? text(facts.kind)),
        badges: facts.overdue === true ? ["overdue"] : [] };
    case "reminders":
      return { line: parts(ref, context), badges: [] };
    case "cost":
      if (facts.reason === "unanswered") {
        return { line: parts(ref, context, count(facts.pushes) > 0 && `${count(facts.pushes)} 条推送没人回`), badges: [] };
      }
      return { line: parts(ref, context, facts.currency === "equivalent_usd" ? "等价花费" : "真钱",
        `已花及预留 $${count(facts.spent_usd).toFixed(2)} / 上限 $${count(facts.limit_usd).toFixed(2)}`), badges: [] };
    case "deliveries":
      if (facts.source === "message_stream")
        return { line: parts(DELIVERY_SOURCES.message_stream, context,
          text(facts.session) && `对账 ${text(facts.session)}`,
          facts.kind === "parity_drift" && `仅参考 ${count(facts.bridge_only)} · 仅采集 ${count(facts.collect_only)}`,
          text(facts.fix)), badges: [] };
      return { line: parts(DELIVERY_SOURCES[text(facts.source)] ?? text(facts.source), ref,
        text(facts.channel) && `${facts.source === "catchup" ? "from" : "to"} ${channelLabel(text(facts.channel))}`,
        text(facts.fix)), badges: [] };
    case "vault_commits":
      return { line: parts(context, text(facts.reason), text(facts.branch), text(facts.worktree)), badges: ["受阻"] };
    case "task_manager_refs":
      if (text(facts.reason) === "repository_extension")
        return { line: parts(context, "从仓库配置里删掉或改正后再发消息",
          Array.isArray(facts.refs) && facts.refs.map((name) => plainName(name)).filter(Boolean).join("、")), badges: [] };
      if (["ref_symlink", "ref_hardlink", "ref_symref_target", "ref_unchecked"].includes(text(facts.reason)))
        return { line: parts(context, "删掉或换成普通文件后再发消息",
          Array.isArray(facts.refs) && facts.refs.map((name) => plainName(name)).filter(Boolean).join("、")), badges: [] };
      return { line: parts(context, `${count(facts.count)} 个分支或标签被改`,
        Array.isArray(facts.refs) && facts.refs.map((name) => plainName(name)).filter(Boolean).slice(0, 5).join("、")), badges: [] };
  }
}

function isPending(value: unknown): value is V1PendingConfirmation {
  return Boolean(value) && typeof value === "object" && (value as { status?: string }).status === "needs_confirmation";
}

/**
 * A count-mismatch 409 from a bulk filter. The backend's mismatch messages both say "match now" and its own tests
 * pin that wording; other 409s (the feature off, a section that cannot be read) keep the server's own reason.
 */
function isCountConflict(err: unknown): boolean {
  return err instanceof V1Error && err.status === 409 && /match now/.test(err.message);
}

function ackCount(section: AttentionSection): number {
  return section.acknowledged_count ?? section.acknowledged?.length ?? 0;
}

/** Single deliveries say 「已核对」. Catch-up gaps and message-stream alerts say 「知道了」. Both only stop the reminder. */
function ackLabel(kind: AttentionKind, item: AttentionItem): string | null {
  if (!ACKABLE.has(kind)) return null;
  if (kind === "deliveries" && item.facts.source !== "catchup" && item.facts.source !== "message_stream") return "已核对";
  return "知道了";
}

function actionNote(kind: AttentionKind): string | null {
  if (!ACKABLE.has(kind)) return null;
  if (kind === "intents") return `${ACK_COPY}${ACK_INTENT_COPY}${REJECT_COPY}「建任务」按这条意图建一个任务。`;
  if (kind === "ledger") return `${ACK_COPY}${CLOSE_COPY}`;
  if (kind === "schedules") return `${ACK_COPY}${DISABLE_COPY}`;
  if (kind === "deliveries") return `${ACK_COPY}${CHECKED_COPY}`;
  return ACK_COPY;
}

function namedId(item: AttentionItem, prefix: string, pattern: RegExp): string {
  if (item.ref && pattern.test(item.ref.trim())) return item.ref.trim();
  return item.key.startsWith(prefix) ? item.key.slice(prefix.length) : item.key;
}

function safeDecodeUriComponent(raw: string): string {
  try {
    return decodeURIComponent(raw);
  } catch {
    return "";
  }
}

/** Extract `(taskId, step)` for a gate attention item from its `#tasks/<id>?gate=<step>` link and facts. */
function parseGateTarget(item: AttentionItem): { taskId: string; step: string } | null {
  const href = item.href ?? "";
  const match = /^#tasks\/([^/?#]+)(?:\?([^#]*))?/.exec(href);
  if (!match) return null;
  const taskId = safeDecodeUriComponent(match[1]);
  const query = new URLSearchParams(match[2] ?? "");
  const step = (typeof item.facts.step === "string" && item.facts.step.trim()) || query.get("gate") || "";
  if (!taskId || !step) return null;
  return { taskId, step };
}

/** Extract Manager target and web conversation id for a web chat confirmation item (`#chat?...`). */
function parseConfirmationChat(item: AttentionItem): { managerId: string; sessionId?: string } | null {
  const channel = typeof item.facts.channel === "string" ? item.facts.channel : "";
  const href = item.href ?? "";
  if (channel !== "web" && !href.startsWith("#chat")) return null;
  const query = new URLSearchParams(href.includes("?") ? href.slice(href.indexOf("?") + 1) : "");
  const managerId = query.get("target") || (typeof item.facts.manager_id === "string" && item.facts.manager_id) || "manager";
  const sessionId = query.get("conversation") || query.get("session") || undefined;
  return { managerId, sessionId };
}

/** Extract numeric cost-hold id from `cost:<id>` or `C-<id>`. */
function parseCostHoldId(item: AttentionItem): number {
  const raw = item.key.startsWith("cost:") ? item.key.slice("cost:".length)
    : item.ref?.startsWith("C-") ? item.ref.slice(2) : "";
  const id = Number(raw);
  return Number.isInteger(id) && id > 0 ? id : 0;
}

/** Suggested raised USD limit for an inline spend hold extension. */
function suggestedCostLimit(facts: Record<string, unknown>): string {
  const spent = typeof facts.spent_usd === "number" ? facts.spent_usd : 0;
  const limit = typeof facts.limit_usd === "number" ? facts.limit_usd : 0;
  const next = Math.max(limit * 2, spent * 1.5, 0.01);
  return String(Math.ceil(next * 100) / 100);
}

/** Extract `(taskId, stepId, failureId)` for a releasable step failure hold. */
function parseFailureHoldTarget(item: AttentionItem): { taskId: string; stepId: string; failureId: number } | null {
  if (!item.key.startsWith("failure:")) return null;
  const failureId = typeof item.facts.failure_id === "number"
    ? item.facts.failure_id
    : Number(item.key.slice("failure:".length));
  const stepId = typeof item.facts.step_id === "string" ? item.facts.step_id.trim() : "";
  const hrefMatch = /^#tasks\/([^/?#]+)/.exec(item.href ?? "");
  const taskId = (hrefMatch ? safeDecodeUriComponent(hrefMatch[1]) : "") || item.context.trim();
  if (!taskId || !stepId || !Number.isInteger(failureId) || failureId <= 0) return null;
  return { taskId, stepId, failureId };
}

/** Extract `taskId` for a network-pause attention hold (`network_pause:<task_id>`). */
function parseNetworkPauseTaskId(item: AttentionItem): string {
  if (!item.key.startsWith("network_pause:") && item.facts.kind !== "network") return "";
  const fromKey = item.key.startsWith("network_pause:") ? item.key.slice("network_pause:".length).trim() : "";
  const hrefMatch = /^#tasks\/([^/?#]+)/.exec(item.href ?? "");
  return fromKey || (hrefMatch ? safeDecodeUriComponent(hrefMatch[1]) : "") || item.context.trim();
}

interface AckResult { count: number; not_ackable: { use?: string }[] }

function isAckResult(value: unknown): value is AckResult {
  return Boolean(value) && typeof value === "object" && Array.isArray((value as AckResult).not_ackable)
    && typeof (value as AckResult).count === "number";
}

function Item({ kind, item, onChanged, getPageSignal, onActionError }: {
  kind: AttentionKind;
  item: AttentionItem;
  onChanged: () => Promise<void>;
  getPageSignal: () => AbortSignal | undefined;
  onActionError: (message: string) => void;
}) {
  const { line, badges } = details(kind, item);
  const paused = kind === "schedules" && Array.isArray(item.facts.alerts) && item.facts.alerts.includes("unanswered");
  const scheduleId = kind === "schedules" && item.key.startsWith("schedule:") ? item.key.slice("schedule:".length) : "";
  const reportId = kind === "task_manager_refs" && item.key.startsWith("tm_refs:") ? Number(item.key.slice("tm_refs:".length)) : 0;
  const gateTarget = kind === "gates" ? parseGateTarget(item) : null;
  const confirmChat = kind === "confirmations" ? parseConfirmationChat(item) : null;
  const costHoldId = kind === "cost" ? parseCostHoldId(item) : 0;
  const costUnanswered = kind === "cost" && item.facts.reason === "unanswered";
  const spentUsd = typeof item.facts.spent_usd === "number" ? item.facts.spent_usd : null;
  const limitUsd = typeof item.facts.limit_usd === "number" ? item.facts.limit_usd : null;
  const costCapReached = spentUsd !== null && limitUsd !== null && spentUsd >= limitUsd;
  const failureTarget = kind === "failure_holds" ? parseFailureHoldTarget(item) : null;
  const networkPauseTaskId = kind === "failure_holds" && !failureTarget ? parseNetworkPauseTaskId(item) : "";
  const label = ackLabel(kind, item);
  const [busy, setBusy] = useState(false);
  const [resumeError, setResumeError] = useState("");
  const [gateOpen, setGateOpen] = useState(false);
  const [gateReply, setGateReply] = useState("");
  const [costOpen, setCostOpen] = useState(false);
  const [costLimit, setCostLimit] = useState(() => suggestedCostLimit(item.facts));
  const itemMounted = useRef(true);
  useEffect(() => {
    itemMounted.current = true;
    return () => {
      itemMounted.current = false;
    };
  }, []);
  async function operate(path: string, body: unknown, stuck: string) {
    if (busy) return;
    setBusy(true); setResumeError("");
    try {
      const result = await callV1(path, body);
      if (isPending(result)) {
        const confirmed = await confirmV1(result.confirmation_id, result.session);
        if (isPending(confirmed)) { setResumeError(stuck); return; }
      } else if (isAckResult(result)) {
        const refused = result.not_ackable.map((row) => row.use).filter(Boolean).join(" ");
        if (refused) setResumeError(refused);
        else if (result.count === 0) setResumeError("这一项已经不在列表里。");
        if (result.count > 0) await onChanged();
        return;
      }
      await onChanged();
    } catch (err) { setResumeError(errorText(err)); }
    finally { setBusy(false); }
  }
  async function submitGateReply() {
    if (!gateTarget || busy) return;
    const answer = gateReply.trim();
    if (!answer) { setResumeError("请输入回复内容。"); return; }
    setBusy(true); setResumeError("");
    try {
      await postGateMessage(gateTarget.taskId, gateTarget.step, { text: answer });
      setGateReply("");
      setGateOpen(false);
      await onChanged();
    } catch (err) { setResumeError(errorText(err)); }
    finally { setBusy(false); }
  }
  async function submitGateEnd() {
    if (!gateTarget || busy) return;
    setBusy(true); setResumeError("");
    try {
      await endGateDiscussion(gateTarget.taskId, gateTarget.step, gateReply);
      setGateReply("");
      setGateOpen(false);
      await onChanged();
    } catch (err) { setResumeError(errorText(err)); }
    finally { setBusy(false); }
  }
  async function handleNetworkPauseAction(action: "restart" | "stop") {
    if (!networkPauseTaskId || busy) return;
    const signal = getPageSignal();
    if (!signal || signal.aborted) return;
    setBusy(true); setResumeError(""); onActionError("");
    try {
      await stopTask(networkPauseTaskId);
      if (signal.aborted) return;
      if (action === "restart") {
        const settled = await waitForTaskInactive(networkPauseTaskId, signal);
        if (signal.aborted) return;
        if (!settled) throw new Error("任务仍在停止中，请稍后再试。");
        await startTask(networkPauseTaskId);
        if (signal.aborted) return;
      }
      await onChanged();
    } catch (err) {
      if (signal.aborted) return;
      const message = errorText(err);
      if (itemMounted.current) setResumeError(message);
      else onActionError(message);
    } finally {
      if (itemMounted.current && !signal.aborted) setBusy(false);
    }
  }
  async function replyConfirmation(choice: "确认" | "取消") {
    if (!confirmChat || busy) return;
    setBusy(true); setResumeError("");
    try {
      await sendChat(choice, confirmChat.sessionId, undefined, { kind: "manager", id: confirmChat.managerId });
      await onChanged();
    } catch (err) { setResumeError(errorText(err)); }
    finally { setBusy(false); }
  }
  async function submitCostExtend() {
    if (!costHoldId || busy) return;
    const amount = Number(costLimit.trim());
    const spent = typeof item.facts.spent_usd === "number" ? item.facts.spent_usd : 0;
    if (!costLimit.trim() || !Number.isFinite(amount) || amount <= spent) {
      setResumeError(`新上限需大于已花金额 $${spent.toFixed(2)}。`);
      return;
    }
    setBusy(true); setResumeError("");
    try {
      const result = await callV1("/api/v1/cost_holds/decide", {
        hold_id: costHoldId, decision: "continue", new_limit_usd: amount, via: "api",
      });
      if (isPending(result)) {
        const confirmed = await confirmV1(result.confirmation_id, result.session);
        if (isPending(confirmed)) { setResumeError("仍需要确认后才能继续。"); return; }
      }
      setCostOpen(false);
      await onChanged();
    } catch (err) { setResumeError(errorText(err)); }
    finally { setBusy(false); }
  }
  return (
    <li className="flex min-w-0 flex-col gap-2 py-2.5 text-sm sm:flex-row sm:flex-wrap sm:items-center sm:gap-4">
      <div className="min-w-0 flex-1 space-y-0.5">
        {item.href ? (
          <a href={item.href} className={cn(
            "font-medium [overflow-wrap:anywhere] pointer-coarse:inline-flex pointer-coarse:min-h-11 pointer-coarse:items-center",
            linkClass)}>{text(item.title)}</a>
        ) : (
          <span className="font-medium [overflow-wrap:anywhere]">{text(item.title)}</span>
        )}
        {(line || badges.length > 0) && (
          <div className="flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
            {line && <span className="min-w-0 [overflow-wrap:anywhere]">{line}</span>}
            {badges.map((badge) => (
              <Badge key={badge} variant="warning" className="gap-1">
                <AlertTriangle className="h-3 w-3" aria-hidden="true" />{badge}
              </Badge>
            ))}
          </div>
        )}
      </div>
      {item.since && (
        <time dateTime={item.since} title={new Date(item.since).toLocaleString()}
          className="shrink-0 text-xs tabular-nums text-muted-foreground">
          {sinceText(item.since)} ago
        </time>
      )}
      <div className="flex shrink-0 flex-wrap gap-2">
        {gateTarget && (
          <Button type="button" size="sm" variant={gateOpen ? "outline" : "default"} className="shrink-0" disabled={busy}
            onClick={() => { setGateOpen((open) => !open); setResumeError(""); }}>
            {gateOpen ? "收起回复" : "回答关卡"}
          </Button>
        )}
        {confirmChat && (
          <>
            <Button type="button" size="sm" className="shrink-0" disabled={busy}
              onClick={() => void replyConfirmation("确认")}>确认</Button>
            <Button type="button" variant="outline" size="sm" className="shrink-0" disabled={busy}
              onClick={() => void replyConfirmation("取消")}>取消</Button>
          </>
        )}
        {costHoldId > 0 && (
          costUnanswered ? (
            <>
              <Button type="button" size="sm" className="shrink-0" disabled={busy}
                onClick={() => void operate("/api/v1/cost_holds/decide",
                  { hold_id: costHoldId, decision: "continue", via: "api" }, "仍需要确认后才能继续。")}>继续</Button>
              <Button type="button" variant="outline" size="sm" className="shrink-0" disabled={busy}
                onClick={() => void operate("/api/v1/cost_holds/decide",
                  { hold_id: costHoldId, decision: "stop", via: "api" }, "仍需要确认后才能停止。")}>停止</Button>
            </>
          ) : (
            <>
              <Button type="button" size="sm" variant={costOpen ? "outline" : "default"} className="shrink-0" disabled={busy}
                onClick={() => { setCostLimit(suggestedCostLimit(item.facts)); setCostOpen((open) => !open); setResumeError(""); }}>
                {costOpen ? "取消调整" : "提高上限并继续"}
              </Button>
              <Button type="button" variant="outline" size="sm" className="shrink-0" disabled={busy}
                onClick={() => void operate("/api/v1/cost_holds/decide",
                  { hold_id: costHoldId, decision: "stop", via: "api" }, "仍需要确认后才能停止。")}>停止</Button>
            </>
          )
        )}
        {failureTarget && (
          <>
            <Button type="button" size="sm" className="shrink-0" disabled={busy}
              onClick={() => void operate("/api/v1/tasks/hold_release",
                { task_id: failureTarget.taskId, step_id: failureTarget.stepId, failure_id: failureTarget.failureId, action: "retry" },
                "仍需要确认后才能重试。")}>重试</Button>
            <Button type="button" variant="outline" size="sm" className="shrink-0" disabled={busy}
              onClick={() => void operate("/api/v1/tasks/hold_release",
                { task_id: failureTarget.taskId, step_id: failureTarget.stepId, failure_id: failureTarget.failureId, action: "planner" },
                "仍需要确认后才能交给 Planner。")}>交给 Planner</Button>
            <Button type="button" variant="outline" size="sm" className="shrink-0" disabled={busy}
              onClick={() => void operate("/api/v1/tasks/hold_release",
                { task_id: failureTarget.taskId, step_id: failureTarget.stepId, failure_id: failureTarget.failureId, action: "stop" },
                "仍需要确认后才能停止。")}>停止</Button>
          </>
        )}
        {networkPauseTaskId && (
          <>
            <Button type="button" size="sm" className="shrink-0" disabled={busy}
              onClick={() => void handleNetworkPauseAction("restart")}>重启</Button>
            <Button type="button" variant="outline" size="sm" className="shrink-0" disabled={busy}
              onClick={() => void handleNetworkPauseAction("stop")}>停止</Button>
          </>
        )}
        {kind === "intents" && (
          <Button type="button" size="sm" className="shrink-0" disabled={busy}
            onClick={() => void operate("/api/v1/intents/build",
              { intent_id: namedId(item, "intent:", /^(?:[Ii]-)?\d{1,18}$/) }, "仍需要确认后才能建任务。")}>建任务</Button>
        )}
        {kind === "intents" && (
          <Button type="button" variant="outline" size="sm" className="shrink-0" disabled={busy}
            onClick={() => void operate("/api/v1/intents/reject",
              { intent_id: namedId(item, "intent:", /^(?:[Ii]-)?\d{1,18}$/) }, "仍需要确认后才能拒绝。")}>拒绝</Button>
        )}
        {kind === "ledger" && (
          <Button type="button" variant="outline" size="sm" className="shrink-0" disabled={busy}
            onClick={() => void operate("/api/v1/ledger/action",
              { item: namedId(item, "ledger:", /^(?:[Ll]-)?\d{1,18}$/), action: "close" }, "仍需要确认后才能完成。")}>完成</Button>
        )}
        {scheduleId && !paused && (
          <Button type="button" variant="outline" size="sm" className="shrink-0" disabled={busy}
            onClick={() => void operate("/api/v1/schedule_admin/update",
              { schedule_id: scheduleId, fields: { enabled: false } }, "仍需要确认后才能停用。")}>停用</Button>
        )}
        {paused && (
          <Button type="button" variant="outline" size="sm" className="shrink-0" disabled={busy}
            onClick={() => void operate("/api/v1/schedule_admin/update",
              { schedule_id: scheduleId, fields: { enabled: true } }, "仍需要确认后才能恢复。")}>恢复</Button>
        )}
        {reportId > 0 && (
          <Button type="button" variant="outline" size="sm" className="shrink-0" disabled={busy}
            onClick={() => void operate("/api/v1/tasks/task_manager_ref_report_resolve",
              { report_id: reportId }, "仍需要确认后才能标为已处理。")}>标为已处理</Button>
        )}
        {label && (
          <Button type="button" variant="outline" size="sm" className="shrink-0" disabled={busy}
            onClick={() => void operate("/api/v1/attention/ack", { keys: [item.key] }, "仍需要确认后才能知道了。")}>{label}</Button>
        )}
      </div>
      {gateTarget && gateOpen && (
        <form
          className="flex w-full min-w-0 flex-wrap items-center gap-2 pt-1"
          onSubmit={(event) => { event.preventDefault(); void submitGateReply(); }}
        >
          <Input
            value={gateReply}
            onChange={(event) => { setGateReply(event.target.value); setResumeError(""); }}
            placeholder="输入你的回复…"
            aria-label={`回复关卡 ${text(item.title)}`}
            disabled={busy}
            className="min-w-0 flex-1"
          />
          <Button type="submit" size="sm" disabled={busy || !gateReply.trim()}>
            {busy ? "发送中…" : "发送回复"}
          </Button>
          <Button type="button" variant="outline" size="sm" disabled={busy}
            onClick={() => void submitGateEnd()}>
            {busy ? "处理中…" : "结束讨论"}
          </Button>
        </form>
      )}
      {costHoldId > 0 && !costUnanswered && costOpen && (
        <form
          className="flex w-full min-w-0 flex-wrap items-center gap-2 pt-1"
          onSubmit={(event) => { event.preventDefault(); void submitCostExtend(); }}
        >
          <Input
            inputMode="decimal"
            value={costLimit}
            onChange={(event) => { setCostLimit(event.target.value); setResumeError(""); }}
            aria-label={`新花费上限（美元） ${text(item.title)}`}
            disabled={busy}
            className="w-32 font-mono"
          />
          <Button type="submit" size="sm" disabled={busy}>
            {busy ? "处理中…" : "确认提高并继续"}
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={busy || costCapReached}
            title={costCapReached ? "当前已达或超出上限，需提高上限才能继续。" : undefined}
            onClick={() => void operate("/api/v1/cost_holds/decide",
              { hold_id: costHoldId, decision: "continue", via: "api" }, "仍需要确认后才能继续。")}
          >
            按原上限继续
          </Button>
          {costCapReached && (
            <span className="text-xs text-muted-foreground">已达当前上限，需提高上限才能继续</span>
          )}
        </form>
      )}
      {resumeError && <p role="alert" className="w-full min-w-0 text-xs text-destructive [overflow-wrap:anywhere]">{text(resumeError)}</p>}
    </li>
  );
}

function Acknowledged({ items, total, onChanged }: {
  items: AcknowledgedAttentionItem[]; total: number; onChanged: () => Promise<void>;
}) {
  const [busyKey, setBusyKey] = useState("");
  const [problem, setProblem] = useState("");
  async function undo(item: AcknowledgedAttentionItem) {
    setBusyKey(item.key); setProblem("");
    try {
      await callV1("/api/v1/attention/undo", { keys: [item.key] });
      await onChanged();
    } catch (err) { setProblem(errorText(err)); }
    finally { setBusyKey(""); }
  }
  const hidden = Math.max(0, total - items.length);
  return (
    <details className="mt-3 border-t border-border pt-2">
      <summary className={cn(
        "cursor-pointer rounded-sm text-xs text-muted-foreground pointer-coarse:flex pointer-coarse:min-h-11 pointer-coarse:items-center",
        linkClass)}>已确认（{total}）</summary>
      <ul className="mt-1 divide-y divide-border">
        {items.map((item) => (
          <li key={item.key} className="flex min-w-0 flex-wrap items-center gap-2 py-2 text-sm">
            <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">{text(item.title)}</span>
            <Button type="button" variant="outline" size="sm" disabled={busyKey === item.key}
              onClick={() => void undo(item)}>撤销</Button>
          </li>
        ))}
      </ul>
      {hidden > 0 && (
        <p className="mt-1 text-xs text-muted-foreground">
          另有 {hidden} 项已确认；这里只展示最近 {items.length} 项，超出的项没有逐条撤销入口。
        </p>
      )}
      {problem && <p role="alert" className="mt-1 text-xs text-destructive [overflow-wrap:anywhere]">{text(problem)}</p>}
    </details>
  );
}

/** What the bulk dialog freezes when it opens: a 15-second poll must not change what the operator confirms. */
interface BulkAsk {
  mode: "ack" | "reject";
  count: number;
  items: AttentionItem[];
  more: number;
}

function Section({ section, onChanged, getPageSignal, onActionError }: {
  section: AttentionSection;
  onChanged: () => Promise<void>;
  getPageSignal: () => AbortSignal | undefined;
  onActionError: (message: string) => void;
}) {
  const { kind, state, items } = section;
  const more = Math.max(0, section.count - items.length);
  const how = kind === "deliveries" && items.some((item) => item.facts.source === "message_stream")
    ? "消息流问题请按各项建议检查；投递结果未知的通知不会自动重发，请核对聊天。" : HOW[kind];
  const note = state === "ok" ? actionNote(kind) : null;
  const acknowledged = section.acknowledged ?? [];
  const acknowledgedTotal = ackCount(section);
  const [ask, setAsk] = useState<BulkAsk | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState("");
  function openBulk(mode: BulkAsk["mode"]) {
    setProblem("");
    setAsk({ mode, count: section.count, items, more });
  }
  async function sendBulk() {
    if (!ask) return;
    setBusy(true); setProblem("");
    const path = ask.mode === "ack" ? "/api/v1/attention/ack" : "/api/v1/attention/intents_reject";
    const body = ask.mode === "ack"
      ? { filter: { kinds: [kind] }, expect_count: ask.count }
      : { filter: { kinds: ["intents"] }, expect_count: ask.count };
    try {
      const result = await callV1(path, body);
      if (isPending(result)) {
        const confirmed = await confirmV1(result.confirmation_id, result.session);
        if (isPending(confirmed)) { setProblem("仍需要确认后才能继续。"); return; }
      }
      setAsk(null);
      await onChanged();
    } catch (err) {
      if (isCountConflict(err)) {
        // The snapshot stays: the list behind it is re-read, and the operator cancels and reopens to review.
        setProblem("列表已经变了，请取消后重新核对。");
        await onChanged();
      } else setProblem(errorText(err));
    } finally { setBusy(false); }
  }
  return (
    <section aria-label={TITLES[kind]} className="rounded-lg border border-border bg-card px-5 py-4">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 className="flex items-baseline gap-2 text-sm font-semibold">
          {TITLES[kind]}
          {state === "ok" && section.count > 0 && (
            <span className="tabular-nums text-muted-foreground">{section.count}</span>
          )}
        </h2>
        {state === "ok" && section.count > 0 && ACKABLE.has(kind) && (
          <div className="flex flex-wrap gap-2">
            {kind === "intents" && (
              <Button type="button" variant="outline" size="sm" disabled={busy}
                onClick={() => openBulk("reject")}>全部拒绝（{section.count}）</Button>
            )}
            <Button type="button" variant="outline" size="sm" disabled={busy}
              onClick={() => openBulk("ack")}>全部知道了（{section.count}）</Button>
          </div>
        )}
      </div>
      {state === "error" ? (
        <p role="alert" className="mt-2 flex gap-2 text-sm text-destructive [overflow-wrap:anywhere]">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          Could not read this: {text(section.error)}
        </p>
      ) : (
        <>
          {how && <p className="mt-1 text-xs text-muted-foreground">{how}</p>}
          {note && <p className="mt-1 text-xs text-muted-foreground">{note}</p>}
          <ul className="mt-1 divide-y divide-border">
            {items.map((item) => (
              <Item
                key={item.key}
                kind={kind}
                item={item}
                onChanged={onChanged}
                getPageSignal={getPageSignal}
                onActionError={onActionError}
              />
            ))}
          </ul>
          {more > 0 && <p className="mt-1 text-xs text-muted-foreground">and {more} more</p>}
          {acknowledgedTotal > 0 && (
            <Acknowledged items={acknowledged} total={acknowledgedTotal} onChanged={onChanged} />
          )}
        </>
      )}
      {ask && (
        <ConfirmDialog title={ask.mode === "ack" ? `全部知道了（${ask.count}）` : `全部拒绝（${ask.count}）`}
          onClose={() => { if (!busy) setAsk(null); }}>
          <p className="text-sm text-muted-foreground">
            {ask.mode === "ack" ? ACK_COPY : `${REJECT_COPY}${ACK_INTENT_COPY}`}
          </p>
          <ul className="list-disc space-y-1 pl-5 text-sm">
            {ask.items.map((item) => <li key={item.key} className="[overflow-wrap:anywhere]">{text(item.title)}</li>)}
          </ul>
          {ask.more > 0 && (
            <p className="text-xs text-muted-foreground">另有 {ask.more} 项不在上面的标题里。发送时按 {ask.count} 项核对数目。</p>
          )}
          {problem && <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">{text(problem)}</p>}
          <div className="flex flex-wrap justify-end gap-2">
            <Button type="button" variant="outline" disabled={busy} onClick={() => setAsk(null)}>取消</Button>
            <Button type="button" disabled={busy} onClick={() => void sendBulk()}>{ask.mode === "ack" ? "知道了" : "拒绝"}</Button>
          </div>
        </ConfirmDialog>
      )}
    </section>
  );
}

/** `#todo`: everything that waits for the operator, from `attention.summary`, while the setting is on. */
export function NeedsYouPage() {
  const [summary, setSummary] = useState<AttentionSummary | null>(null);
  const [error, setError] = useState("");
  const [actionError, setActionError] = useState("");
  const [off, setOff] = useState(false);
  const latest = useRef(0);
  const pageAbort = useRef<AbortController | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    pageAbort.current = controller;
    return () => {
      controller.abort();
      pageAbort.current = null;
    };
  }, []);

  const getPageSignal = useCallback(() => pageAbort.current?.signal, []);

  const read = useCallback(async (signal?: AbortSignal) => {
    const seq = ++latest.current;
    try {
      const settings = await attentionSettingsGet();
      if (seq !== latest.current || signal?.aborted) return;
      if (!settings.enabled) {
        setSummary(null); setError(""); setOff(true);
        return;
      }
      const next = await fetchAttention(signal);
      if (seq !== latest.current || signal?.aborted) return;
      setSummary(next); setError(""); setOff(false);
    } catch (err) {
      if (seq !== latest.current || signal?.aborted) return;
      // The setting can also turn off between these two reads.
      if (isAttentionOff(err)) { setSummary(null); setError(""); setOff(true); }
      else setError(errorText(err));
    }
  }, []);

  useEffect(() => startPolling((signal) => read(signal), REFRESH_MS), [read]);

  // Failing logins that were read are left to the banner every page shows (ClaudeCheckBanner reads the same
  // checks); /todo lists them. A logins section that could not be read stays.
  const sections = summary?.sections.filter((s) => s.kind !== "logins" || s.state !== "ok") ?? [];
  const shown = sections.filter((s) => s.state === "error" || (s.state === "ok" && (s.count > 0 || ackCount(s) > 0)));
  const clear = sections.filter((s) => s.state === "ok" && s.count === 0 && ackCount(s) === 0);
  const unknown = sections.filter((s) => s.state === "unknown");
  const total = shown.reduce((sum, s) => sum + (s.state === "ok" ? s.count : 0), 0);
  // "Nothing waits" only when every source was read; otherwise the ones not read are named below.
  const unread = sections.filter((s) => s.state !== "ok").length;
  const headline = total > 0 ? `${plural(total, "thing")} ${total === 1 ? "waits" : "wait"} for you`
    : unread > 0 ? `Nothing found in what could be read; ${plural(unread, "source")} could not be read`
    : "Nothing waits for you";

  return (
    <div className="mx-auto max-w-4xl space-y-4">
      <div className="space-y-1">
        <h1 className="text-xl font-semibold">Needs you</h1>
        {summary && (
          <p className="text-sm text-muted-foreground">
            {headline}
            {" · read "}
            <time dateTime={summary.read_at}>{new Date(summary.read_at).toLocaleTimeString()}</time>
          </p>
        )}
      </div>

      {off && (
        <p role="status" className="text-sm text-muted-foreground">
          This summary is off. Set the system setting <code className="font-mono text-xs">attention.enabled</code> to
          {" "}<code className="font-mono text-xs">true</code> to use it.
        </p>
      )}
      {error && (
        <div role="alert" className="flex flex-wrap items-center gap-3 text-sm text-destructive [overflow-wrap:anywhere]">
          <span>Cannot load what needs you ({text(error)}){summary && "; this is the last summary read."}</span>
          <Button type="button" variant="outline" size="sm" className="min-h-11"
            onClick={() => { setActionError(""); void read(); }}>
            Retry
          </Button>
        </div>
      )}
      {actionError && (
        <div role="alert" className="flex flex-wrap items-center gap-3 text-sm text-destructive [overflow-wrap:anywhere]">
          <span>{text(actionError)}</span>
          <Button type="button" variant="outline" size="sm" onClick={() => setActionError("")}>
            关闭
          </Button>
        </div>
      )}
      {!summary && !error && !off && (
        <p role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin motion-reduce:animate-none" aria-hidden="true" /> Loading…
        </p>
      )}

      {shown.map((section) => (
        <Section
          key={section.kind}
          section={section}
          onChanged={() => read()}
          getPageSignal={getPageSignal}
          onActionError={setActionError}
        />
      ))}

      {summary && (clear.length > 0 || unknown.length > 0) && (
        <div className="space-y-1 text-xs text-muted-foreground">
          {clear.length > 0 && <p>Nothing in: {clear.map((s) => TITLES[s.kind]).join(", ")}.</p>}
          {unknown.length > 0 && <p>Not known on this server: {unknown.map((s) => TITLES[s.kind]).join(", ")}.</p>}
        </div>
      )}
    </div>
  );
}
