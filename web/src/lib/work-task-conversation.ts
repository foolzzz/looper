import { useEffect, useRef, useState } from "react";
import type { WorkFeedRecord } from "@/components/work-activity-feed";
import {
  appendThinkingDelta,
  mergeLiveToolResult,
  settleLiveTools,
  upsertLiveToolStart,
  type LiveToolCall,
  type WorkConversationDetail,
  type WorkConversationProps,
  type WorkIdentity,
  type WorkPaneMessage,
} from "@/components/work-conversation";
import {
  fetchChatHistory,
  ForeignConversationError,
  stopChatReply,
  streamChatThread,
  type ChatHistoryPage,
  type ChatTarget,
  type DbChatMessage,
  type SSEEvent,
  type TaskDetail,
  type TaskTurnState,
  type UserGate,
} from "@/lib/api";
import { historyFrom, joinStaged, pullBack } from "@/lib/composer";
import { isExplicitEnglish } from "@/lib/i18n";
import { randomId } from "@/lib/ids";
import { isSessionEnded } from "@/lib/session";
import {
  isSteerRefused,
  prioritizeFront,
  prioritizeSteerFallback,
  restoreSteerInput,
  startSteer,
  steerFallbackNotice,
  type SteerRollback,
} from "@/lib/steer";
import {
  createStreamRevealScheduler,
  createTextDelta,
  createThinkingDelta,
  mergeChatStreamDeltaBatch,
  type ChatStreamDeltaBatch,
  type StreamRevealScheduler,
} from "@/lib/stream-reveal-scheduler";
import { errorText } from "@/lib/use-action";
import { useReplyStream } from "@/lib/use-reply-stream";
import { useWorkConversationState } from "@/lib/use-work-conversation-state";

/** Inputs for one task thread. The page mounts this only while task conversations are on. */
export interface TaskConversationInput {
  taskId: string;
  detail?: WorkConversationDetail | null;
  task?: TaskDetail;
  onGateChanged?: (gate: UserGate) => void;
}

const UNREADABLE = "无法读取这条事件";
const INTERRUPTED = "这一轮被中断，内容已保留";
const STOPPING = "正在停止…";
const CONNECT_FAILED = "连接失败，请检查服务器是否运行。";
const STREAM_LOST = "回复流已断开，服务端可能仍在运行";
const INVALID_PAGE = "服务器返回了无效的对话分页。";
const THREAD_RETRY_INITIAL_MS = 1000;
const THREAD_RETRY_MAX_MS = 15_000;
const REPLY_RECOVERY_POLL_MS = 2500;
const COMMANDS = ["/stop", "/done", "/pause", "/background", "/takeover", "/start"] as const;
const QUEUED_REASONS = ["cap", "turn"] as const;
const SWITCH_REASONS = ["busy", "invalid_profile", "runtime_unsupported", "sandbox_required_runtime_unsupported"] as const;
const FRESH_REASONS = ["context_bound", "read_only_open", "resume_failed"] as const;
const STOP_METHODS = ["control", "cancel", "kill"] as const;
const SUMMARY_MODES = ["direct", "orchestrated"] as const;
const SANDBOX_CATEGORIES = ["network", "write", "other"] as const;
const SANDBOX_CASES = ["not_allowed", "unsupported_client", "unknown", "not_allowable"] as const;
const SANDBOX_CLIENTS = ["go_tls"] as const;
const REF_CHANGES = ["created", "deleted", "moved", "non_fast_forward", "fast_forward_unverified", "unreadable"] as const;
const NOT_RESTORABLE = ["too_many_symrefs", "git_too_old", "chain_outside_refs", "chain_unreadable", "ref_file_unreadable", "overlapping_turn", "other_task_branch", "ref_backend_unsupported"] as const;
const SANDBOX_NOTICES = ["first_enable_in_place", "refs_unreadable", "project_instructions_skipped"] as const;
const REFUSED = ["work_mode_off", "runtime_unsupported", "sandbox_required_runtime_unsupported", "budget", "outbound_review_unavailable", "workspace", "shutting_down", "review_hook_disabled", "cli_unverified", "manager_answers_off", "mcp_unresolved", "sandbox_unavailable", "readback_unavailable", "launch_setting_mismatch", "mcp_set_mismatch", "mcp_launcher_unsafe", "network_policy_invalid", "workspace_not_repo_root", "workspace_is_home", "workspace_contains_trusted_config", "workspace_in_system_dir", "workspace_overlaps_session", "workspace_unavailable", "worktree_unsupported", "head_moved", "head_detached", "private_tmpdir_unusable", "ref_symlink", "mcp_unsupported_on_runtime", "runner_setup_mismatch", "outside_model_mode"] as const;

type RefChange = { ref: string; change: (typeof REF_CHANGES)[number]; old: string | null; new: string | null }
  & ({ restore: string } | { restore: null; not_restorable: (typeof NOT_RESTORABLE)[number] });
type ToolPayload = { tool_use_id: string; name: string; args: string; result: string; is_error: boolean };
type TaskEvent =
  | { kind: "accepted"; reason: "duplicate" }
  | { kind: "starting"; status: string }
  | { kind: "command"; command: (typeof COMMANDS)[number] }
  | { kind: "queued"; reason: (typeof QUEUED_REASONS)[number]; position: number; active: number }
  | { kind: "model_switched"; from_profile_id: string; to_profile_id: string }
  | { kind: "model_switch_rejected"; profile_id: string | null; reason: (typeof SWITCH_REASONS)[number] }
  | { kind: "session_fresh"; reason: (typeof FRESH_REASONS)[number]; detail: string }
  | { kind: "stopped"; method: (typeof STOP_METHODS)[number] }
  | { kind: "turn_summary"; files: string[]; commit: string | null; mode: (typeof SUMMARY_MODES)[number]; uncommitted?: string[]; unverified?: string[] }
  | { kind: "sandbox_denial"; tool_use_id: string; category: (typeof SANDBOX_CATEGORIES)[number]; case: (typeof SANDBOX_CASES)[number]; target: string | null; client: (typeof SANDBOX_CLIENTS)[number] | null; command_name: string }
  | { kind: "ref_report"; message_id: string | null; report_id: number | null; changes: RefChange[]; info: RefChange[];
      head: { before: string | null; after: string | null } | null; own_commits: number; needs_you: boolean }
  | { kind: "sandbox_notice"; notice: (typeof SANDBOX_NOTICES)[number]; detail: string; message_id?: string | null }
  | { kind: "refused"; reason: "orchestrated"; status: string }
  | { kind: "refused"; reason: (typeof REFUSED)[number] };

interface Live {
  taskId: string;
  messages: WorkPaneMessage[];
  records: WorkFeedRecord[];
  eventKeys: Map<string, string>;
  history: WorkConversationProps["history"];
  historyError: string;
  phase: string;
  thinking: string;
  liveTools: LiveToolCall[];
  notice: string;
  replying: boolean;
  canSteer: boolean;
  turnState?: TaskTurnState;
  earlier: "hidden" | "ready" | "loading" | "error";
  earlierError: string;
  stopping: boolean;
}

interface ParsedPage {
  messages: WorkPaneMessage[];
  records: WorkFeedRecord[];
  keys: Map<string, string>;
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  !!value && typeof value === "object" && !Array.isArray(value);
const isString = (value: unknown): value is string => typeof value === "string";
const isInteger = (value: unknown): value is number => typeof value === "number" && Number.isInteger(value);
const oneOf = <T extends string>(value: unknown, options: readonly T[]): value is T =>
  typeof value === "string" && (options as readonly string[]).includes(value);
const SUMMARY_KEYS = ["kind", "files", "commit", "mode"] as const;
const SUMMARY_OPTIONAL = ["uncommitted", "unverified"] as const;
const exactKeys = (value: Record<string, unknown>, expected: readonly string[]) => {
  const got = Object.keys(value);
  return got.length === expected.length && expected.every((key) => got.includes(key));
};

/** Canonical JSON so a live event and its persisted copy share one identity. */
function stable(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map((item) => stable(item)).join(",")}]`;
  if (isRecord(value)) {
    return `{${Object.keys(value).sort().map((key) => `${JSON.stringify(key)}:${stable(value[key])}`).join(",")}}`;
  }
  return JSON.stringify(value) ?? "null";
}

function parseContent(content: string): unknown {
  try {
    return JSON.parse(content) as unknown;
  } catch {
    return undefined;
  }
}

function asTool(value: unknown): ToolPayload | null {
  if (!isRecord(value) || !exactKeys(value, ["tool_use_id", "name", "args", "result", "is_error"])) return null;
  if (!isString(value.tool_use_id) || value.tool_use_id === "" || !isString(value.name) || !isString(value.args)
    || !isString(value.result) || typeof value.is_error !== "boolean") return null;
  return { tool_use_id: value.tool_use_id, name: value.name, args: value.args, result: value.result, is_error: value.is_error };
}

const isNullableString = (value: unknown): value is string | null => value === null || isString(value);

function asRefChanges(value: unknown): RefChange[] | null {
  if (!Array.isArray(value)) return null;
  const found: RefChange[] = [];
  for (const item of value) {
    if (!isRecord(item) || !exactKeys(item, ["ref", "change", "old", "new", "restore",
        ..."not_restorable" in item ? ["not_restorable"] : []]) || !isString(item.ref)
      || !oneOf(item.change, REF_CHANGES) || !isNullableString(item.old) || !isNullableString(item.new)) return null;
    const entry = { ref: item.ref, change: item.change, old: item.old, new: item.new };
    if (isString(item.restore) && !("not_restorable" in item)) found.push({ ...entry, restore: item.restore });
    else if (item.restore === null && oneOf(item.not_restorable, NOT_RESTORABLE)) {
      found.push({ ...entry, restore: null, not_restorable: item.not_restorable });
    } else return null;
  }
  return found;
}

function asEvent(value: unknown): TaskEvent | null {
  if (!isRecord(value) || !isString(value.kind)) return null;
  switch (value.kind) {
    case "accepted":
      return exactKeys(value, ["kind", "reason"]) && value.reason === "duplicate" ? { kind: "accepted", reason: "duplicate" } : null;
    case "starting":
      return exactKeys(value, ["kind", "status"]) && isString(value.status) ? { kind: "starting", status: value.status } : null;
    case "command":
      return exactKeys(value, ["kind", "command"]) && oneOf(value.command, COMMANDS) ? { kind: "command", command: value.command } : null;
    case "queued":
      return exactKeys(value, ["kind", "reason", "position", "active"]) && oneOf(value.reason, QUEUED_REASONS)
        && isInteger(value.position) && isInteger(value.active) && value.active >= 0
        ? { kind: "queued", reason: value.reason, position: value.position, active: value.active } : null;
    case "model_switched":
      return exactKeys(value, ["kind", "from_profile_id", "to_profile_id"]) && isString(value.from_profile_id) && isString(value.to_profile_id)
        ? { kind: "model_switched", from_profile_id: value.from_profile_id, to_profile_id: value.to_profile_id } : null;
    case "model_switch_rejected":
      return exactKeys(value, ["kind", "profile_id", "reason"]) && (value.profile_id === null || isString(value.profile_id))
        && oneOf(value.reason, SWITCH_REASONS)
        ? { kind: "model_switch_rejected", profile_id: value.profile_id, reason: value.reason } : null;
    case "session_fresh":
      return exactKeys(value, ["kind", "reason", "detail"]) && oneOf(value.reason, FRESH_REASONS) && isString(value.detail)
        ? { kind: "session_fresh", reason: value.reason, detail: value.detail } : null;
    case "stopped":
      return exactKeys(value, ["kind", "method"]) && oneOf(value.method, STOP_METHODS) ? { kind: "stopped", method: value.method } : null;
    case "turn_summary":
      if (!exactKeys(value, [...SUMMARY_KEYS, ...SUMMARY_OPTIONAL.filter((key) => key in value)])
        || !Array.isArray(value.files) || !value.files.every(isString)
        || !(value.commit === null || isString(value.commit)) || !oneOf(value.mode, SUMMARY_MODES)) return null;
      if (!SUMMARY_OPTIONAL.every((key) => !(key in value) || (Array.isArray(value[key]) && (value[key] as unknown[]).every(isString)))) return null;
      return { kind: "turn_summary", files: value.files, commit: value.commit, mode: value.mode,
        ...("uncommitted" in value ? { uncommitted: value.uncommitted as string[] } : {}),
        ...("unverified" in value ? { unverified: value.unverified as string[] } : {}) };
    case "sandbox_denial":
      return exactKeys(value, ["kind", "tool_use_id", "category", "case", "target", "client", "command_name"])
        && isString(value.tool_use_id) && oneOf(value.category, SANDBOX_CATEGORIES) && oneOf(value.case, SANDBOX_CASES)
        && (value.target === null || isString(value.target)) && (value.client === null || oneOf(value.client, SANDBOX_CLIENTS))
        && isString(value.command_name)
        ? { kind: "sandbox_denial", tool_use_id: value.tool_use_id, category: value.category, case: value.case,
          target: value.target, client: value.client, command_name: value.command_name } : null;
    case "ref_report": {
      if (!exactKeys(value, ["kind", "message_id", "report_id", "changes", "info", "head", "own_commits", "needs_you"])
        || !isNullableString(value.message_id)) return null;
      const changes = asRefChanges(value.changes);
      const info = asRefChanges(value.info);
      const head = value.head;
      const headOk = head === null || (isRecord(head) && exactKeys(head, ["before", "after"])
        && isNullableString(head.before) && isNullableString(head.after));
      if (!changes || !info || !headOk || !(value.report_id === null || isInteger(value.report_id))
        || !isInteger(value.own_commits) || value.own_commits < 0 || typeof value.needs_you !== "boolean") return null;
      return { kind: "ref_report", message_id: value.message_id, report_id: value.report_id as number | null, changes, info,
        head: head as { before: string | null; after: string | null } | null, own_commits: value.own_commits,
        needs_you: value.needs_you };
    }
    case "sandbox_notice":
      return exactKeys(value, ["kind", "notice", "detail", ..."message_id" in value ? ["message_id"] : []])
        && oneOf(value.notice, SANDBOX_NOTICES) && isString(value.detail)
        && (!("message_id" in value) || isNullableString(value.message_id))
        ? { kind: "sandbox_notice", notice: value.notice, detail: value.detail,
            ...("message_id" in value ? { message_id: value.message_id as string | null } : {}) } : null;
    case "refused":
      if (exactKeys(value, ["kind", "reason", "status"]) && value.reason === "orchestrated" && isString(value.status)) {
        return { kind: "refused", reason: "orchestrated", status: value.status };
      }
      return exactKeys(value, ["kind", "reason"]) && oneOf(value.reason, REFUSED) ? { kind: "refused", reason: value.reason } : null;
    default:
      return null;
  }
}

const CHANGE_TEXT: Record<RefChange["change"], string> = {
  created: "新建", deleted: "被删除", moved: "被移动", non_fast_forward: "被改写（不是快进）",
  fast_forward_unverified: "无法确认是否为快进",
  unreadable: "没有读取，是否变化未知",
};
const shortId = (id: string | null) => (id ? id.slice(0, 8) : "无");
const NON_FAST_FORWARD_WARNING = "执行 reset --hard、rebase 或 commit --amend 之后恢复这个引用，工作区会留下一份撤销那些提交的差异；不要不看就提交它。";
const FAST_FORWARD_UNVERIFIED_WARNING = "没能确认这是不是快进（提交历史太长或对象读不了），所以不能说它被重置过；请自己检查，确认是改写后再用恢复命令。";
const NOT_RESTORABLE_TEXT: Record<(typeof NOT_RESTORABLE)[number], string> = {
  too_many_symrefs: "仓库里的符号引用太多，没有逐跳记录",
  git_too_old: "本机的 git 版本低于 2.46，无法核对并改写符号引用",
  chain_outside_refs: "引用链经过 refs/ 之外的名字（例如 HEAD），Looper 不改写它",
  chain_unreadable: "git 读不出引用链中的某一跳",
  ref_file_unreadable: "它要读的引用文件或目录是指向别处的链接、不是独立的普通文件、过大或读取失败，Looper 没有读它",
  overlapping_turn: "可能涉及另一个任务的改动（它的管家回合和本轮时间重叠，或恢复命令会改到、可能改到它仍在用的分支及该分支指向的引用），恢复可能撤掉那个任务的改动",
  other_task_branch: "它是另一个仍未结束的任务的分支，恢复可能撤掉那个任务的改动",
  ref_backend_unsupported: "这个仓库的引用不是用 files 格式存储（例如 reftable），或无法确定存储格式，这份报告只供参考，请自己检查",
};
const SKIP_REASONS: Record<string, string> = {
  outside: "解析到任务目录之外", other_repository: "在任务目录内的另一个仓库里", not_an_instruction_file: "链接指向的不是说明文件",
  symlink: "打开时路径变成了链接", hard_linked: "有其他硬链接", not_regular: "不是普通文件", too_large: "文件过大", io_error: "无法读取",
  budget_exhausted: "前面的文件已用完总大小上限", not_utf8: "不是 UTF-8",
};
// The server's detail is "<file>: <reason>" per file, joined by "; ": show each reason in Chinese, an unknown one as sent.
function skippedInstructionsText(detail: string): string {
  const files = detail.split("; ").map((item) => {
    const at = item.indexOf(": ");
    if (at < 0) return item;
    const reason = item.slice(at + 2);
    return `${item.slice(0, at)}（${SKIP_REASONS[reason] ?? reason}）`;
  });
  return `项目指令文件未读取：${files.join("；")}。v1 的任务管家不加载项目技能、命令和子目录里的 CLAUDE.md。`;
}
const FIRST_ENABLE_TEXT = "管家在你的真实检出目录里直接改文件；v1 只报告分支和标签的变化，不会恢复，删掉的对象也找不回来，建议先把重要分支推送或备份。";

const REFS_UNREADABLE_TEXT = "本轮结束后没能重新读取分支和标签，这一轮对它们的改动（如果有）没有被报告；请自己检查 git branch 和 git tag。";

function refChangeText(change: RefChange): string {
  const warning = change.change === "non_fast_forward" ? ` ${NON_FAST_FORWARD_WARNING}`
    : change.change === "fast_forward_unverified" ? ` ${FAST_FORWARD_UNVERIFIED_WARNING}` : "";
  const unrestorable = change.restore === null
    ? ` 不能给出恢复命令：${NOT_RESTORABLE_TEXT[change.not_restorable]}；请自己检查这个引用。` : "";
  return `${change.ref} ${CHANGE_TEXT[change.change]}（${shortId(change.old)} → ${shortId(change.new)}）${warning}${unrestorable}`;
}

function refReportText(event: Extract<TaskEvent, { kind: "ref_report" }>): string {
  const commands = [...event.changes, ...event.info].flatMap((change) => change.restore === null ? [] : [change.restore]);
  const parts = [commands.length ? "本轮之后引用有变化，Looper 不会自动恢复，下面的恢复命令由你自己决定是否执行："
    : "本轮之后引用有变化，Looper 不会自动恢复，这次没有可给出的恢复命令。"];
  parts.push(...event.changes.map(refChangeText).map((line) => `- ${line}`));
  parts.push(...event.info.map((change) => `- ${refChangeText(change)}（属于另一个 Looper 任务）`));
  if (new Set(commands).size < commands.length) parts.push("命令相同的几项由一条命令一起恢复，执行一次即可。");
  if (event.needs_you) parts.push("这些变化已列入「需要你处理」。");
  if (event.head) {
    parts.push(`HEAD 从 ${event.head.before ?? "detached"} 变成 ${event.head.after ?? "detached"}，不会自动切回；`
      + "下一轮需要把任务分支重新检出，或改记录的任务分支。");
  }
  if (event.own_commits > 0) parts.push(`本轮有 ${event.own_commits} 个提交由任务管家自己做。`);
  return parts.join("\n");
}

/** The commands of an event, shown in code font under its text. */
function taskEventCode(event: TaskEvent): string[] {
  if (event.kind !== "ref_report") return [];
  return [...new Set([...event.changes, ...event.info].flatMap((change) => change.restore === null ? [] : [change.restore]))];
}

function taskEventText(event: TaskEvent): string {
  switch (event.kind) {
    case "queued":
      return `排队中：已有 ${event.active} 个任务管家在工作`;
    case "model_switched":
      return `模型已切换：${event.from_profile_id} → ${event.to_profile_id}`;
    case "model_switch_rejected":
      return event.profile_id ? `模型未切换（${event.reason}：${event.profile_id}）` : `模型未切换（${event.reason}）`;
    case "session_fresh":
      return `${event.detail}（${event.reason}）`;
    case "accepted":
      return "已接受（duplicate）";
    case "starting":
      return event.status;
    case "command":
      return event.command;
    case "stopped":
      return `已停止（${event.method}）`;
    case "turn_summary": {
      const files = event.files.length ? ` · ${event.files.join("、")}` : "";
      const commit = event.commit ? ` · ${event.commit}` : "";
      const kept = event.uncommitted?.length ? ` · 以下文件在本轮开始前就有未提交改动，未自动提交：${event.uncommitted.join("、")}` : "";
      const unsure = event.unverified?.length ? ` · 以下文件无法确认是否为本轮前已有的改动（文件过大或数量过多），未自动提交：${event.unverified.join("、")}` : "";
      return `${event.mode}${files}${commit}${kept}${unsure}`;
    }
    case "sandbox_denial": {
      const command = event.command_name ? `命令 ${event.command_name}` : "命令";
      const target = event.target ? `\`${event.target}\`` : "";
      if (event.case === "unsupported_client") {
        // A known client (e.g. gh) is unsupported whether or not the host is on the allowlist, so never claim it is listed.
        const kind = event.command_name ? `${event.command_name} 这类命令` : "这类命令";
        return `${kind}在 v1 的管家会话里不受支持，放行域名不会让它可用`;
      }
      if (event.case === "unknown") return `被沙箱拒绝（${event.category}）`;
      if (event.case === "not_allowable") return `${command} 访问 ${target || "该目的地"} 被拒绝：v1 不能放行这类目的地（本机、内网地址或不合规的主机名）`;
      if (event.category === "write") return `${command} 写 ${target || "工作目录之外"} 被拒绝：管家会话只能写任务目录`;
      return `${command} 访问 ${target || "网络"} 被拒绝；该域名不在本项目的白名单里，操作者可在项目的任务管家沙箱设置里放行`;
    }
    case "ref_report":
      return refReportText(event);
    case "sandbox_notice":
      if (event.notice === "project_instructions_skipped") return skippedInstructionsText(event.detail);
      return event.notice === "first_enable_in_place" ? FIRST_ENABLE_TEXT : REFS_UNREADABLE_TEXT;
    case "refused":
      return "status" in event ? `已拒绝（${event.reason}：${event.status}）` : `已拒绝（${event.reason}）`;
    default:
      return UNREADABLE;
  }
}

const codeOf = (event: TaskEvent) => {
  const code = taskEventCode(event);
  return code.length ? { code } : {};
};

function unreadable(id: string, createdAt?: string): WorkFeedRecord {
  return { source: "task-event", id, ...(createdAt ? { created_at: createdAt } : {}), kind: "unreadable", text: UNREADABLE };
}

function toolRecord(tool: ToolPayload, createdAt?: string): Extract<WorkFeedRecord, { source: "tool" }> {
  const pending = tool.result === "" && !tool.is_error;
  return {
    source: "tool",
    id: tool.tool_use_id,
    ...(createdAt ? { created_at: createdAt } : {}),
    name: tool.name,
    args: tool.args,
    ...(pending ? {} : { result: tool.result, isError: tool.is_error }),
  };
}

/** A later empty result does not wipe a tool row that already finished. */
function upsertTool(records: WorkFeedRecord[], tool: ToolPayload, createdAt?: string) {
  const next = toolRecord(tool, createdAt);
  const index = records.findIndex((record) => record.source === "tool" && record.id === tool.tool_use_id);
  if (index < 0) {
    records.push(next);
    return;
  }
  const previous = records[index];
  if (previous.source === "tool" && previous.result !== undefined && next.result === undefined) return;
  records[index] = { ...previous, ...next, created_at: previous.created_at ?? next.created_at };
}

function withStopped(messages: WorkPaneMessage[]): WorkPaneMessage[] {
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    if (messages[index]?.role !== "assistant") continue;
    if (messages[index].outcome === "stopped") return messages;
    const next = messages.slice();
    next[index] = { ...messages[index], outcome: "stopped" };
    return next;
  }
  return messages;
}

function badKey(payload: unknown): string {
  return `bad:${stable(payload)}`;
}

function readTaskHistory(rows: DbChatMessage[]): ParsedPage {
  const messages: WorkPaneMessage[] = [];
  const records: WorkFeedRecord[] = [];
  const keys = new Map<string, string>();
  const pushBad = (id: string, createdAt: string | undefined, key: string) => {
    if (keys.has(key)) return;
    keys.set(key, id);
    records.push(unreadable(id, createdAt));
  };
  for (const row of rows) {
    if (row.role === "user" || row.role === "assistant") {
      messages.push({ id: row.message_id, role: row.role, content: row.content, created_at: row.created_at });
      continue;
    }
    const parsed = parseContent(row.content);
    if (row.role === "tool") {
      const tool = asTool(parsed);
      if (!tool) pushBad(row.message_id, row.created_at, parsed === undefined ? `bad-text:${row.content}` : badKey(parsed));
      else upsertTool(records, tool, row.created_at);
      continue;
    }
    if (row.role === "event") {
      const event = asEvent(parsed);
      if (!event) {
        pushBad(row.message_id, row.created_at, parsed === undefined ? `bad-text:${row.content}` : badKey(parsed));
        continue;
      }
      if (event.kind === "model_switched" && event.from_profile_id === event.to_profile_id) continue;
      const canonical = stable(event);
      if (!keys.has(canonical)) {
        keys.set(canonical, row.message_id);
        records.push({ source: "task-event", id: row.message_id, created_at: row.created_at, kind: event.kind, text: taskEventText(event), ...codeOf(event) });
      }
      if (event.kind === "stopped") {
        const marked = withStopped(messages);
        messages.splice(0, messages.length, ...marked);
      }
      continue;
    }
    pushBad(row.message_id, row.created_at, parsed === undefined ? `bad-text:${row.content}` : badKey(parsed));
  }
  return { messages, records, keys };
}

function foldLive(records: WorkFeedRecord[], keys: Map<string, string>, kind: string, payload: unknown): {
  records: WorkFeedRecord[];
  keys: Map<string, string>;
  stopped: boolean;
} {
  if (kind === "agent.tool.start") {
    if (!isRecord(payload) || !isString(payload.tool_use_id) || payload.tool_use_id === "") {
      return { records, keys, stopped: false };
    }
    const name = isString(payload.name) && payload.name.trim() ? payload.name.trim() : "tool";
    const next = records.slice();
    upsertTool(next, { tool_use_id: payload.tool_use_id, name, args: "", result: "", is_error: false });
    return { records: next, keys, stopped: false };
  }
  if (kind === "agent.tool") {
    const tool = asTool(payload);
    if (!tool) return addBad(records, keys, payload);
    const next = records.slice();
    upsertTool(next, tool);
    return { records: next, keys, stopped: false };
  }
  if (kind !== "task.event") return { records, keys, stopped: false };
  const event = asEvent(payload);
  if (!event) return addBad(records, keys, payload);
  if (event.kind === "model_switched" && event.from_profile_id === event.to_profile_id) {
    return { records, keys, stopped: false };
  }
  const canonical = stable(event);
  const existing = keys.get(canonical);
  if (existing && !existing.startsWith("live:") && !existing.startsWith("unreadable:")) {
    return { records, keys, stopped: event.kind === "stopped" };
  }
  const id = existing ?? `live:${canonical}`;
  const nextKeys = new Map(keys);
  nextKeys.set(canonical, id);
  if (records.some((record) => record.id === id)) return { records, keys: nextKeys, stopped: event.kind === "stopped" };
  return {
    records: [...records, { source: "task-event", id, kind: event.kind, text: taskEventText(event), ...codeOf(event) }],
    keys: nextKeys,
    stopped: event.kind === "stopped",
  };
}

function addBad(records: WorkFeedRecord[], keys: Map<string, string>, payload: unknown): {
  records: WorkFeedRecord[];
  keys: Map<string, string>;
  stopped: boolean;
} {
  const key = badKey(payload);
  if (keys.has(key)) return { records, keys, stopped: false };
  const id = `unreadable:${stable(payload)}`;
  const nextKeys = new Map(keys);
  nextKeys.set(key, id);
  return { records: [...records, unreadable(id)], keys: nextKeys, stopped: false };
}

/** History wins over a live copy of the same payload. A newer tool result wins over an older pending row. */
function mergeHistory(liveRecords: WorkFeedRecord[], liveKeys: Map<string, string>, page: ParsedPage): {
  records: WorkFeedRecord[];
  keys: Map<string, string>;
} {
  const keys = new Map(liveKeys);
  const replaced = new Set<string>();
  for (const [key, id] of page.keys) {
    const existing = keys.get(key);
    if (existing && (existing.startsWith("live:") || existing.startsWith("unreadable:"))) replaced.add(existing);
    if (!existing || existing.startsWith("live:") || existing.startsWith("unreadable:")) keys.set(key, id);
  }
  const records = page.records.slice();
  for (const live of liveRecords) {
    if (replaced.has(live.id)) continue;
    if (live.source === "tool") {
      const index = records.findIndex((record) => record.source === "tool" && record.id === live.id);
      if (index < 0) records.push(live);
      else if (live.result !== undefined && records[index]?.source === "tool" && records[index].result === undefined) {
        records[index] = { ...records[index], result: live.result, isError: live.isError, name: live.name };
      }
      continue;
    }
    if (!records.some((record) => record.id === live.id)) records.push(live);
  }
  return { records, keys };
}

/** Older rows fill gaps. A tool already on the newer page stays as the newer page left it. */
function prependRecords(current: WorkFeedRecord[], currentKeys: Map<string, string>, page: ParsedPage): {
  records: WorkFeedRecord[];
  keys: Map<string, string>;
} {
  const keys = new Map(currentKeys);
  const records = current.slice();
  for (const [key, id] of page.keys) {
    const existing = keys.get(key);
    if (!existing) {
      keys.set(key, id);
      const record = page.records.find((item) => item.id === id);
      if (record) records.push(record);
    } else if ((existing.startsWith("live:") || existing.startsWith("unreadable:")) && !id.startsWith("live:") && !id.startsWith("unreadable:")) {
      keys.set(key, id);
      const index = records.findIndex((item) => item.id === existing);
      const record = page.records.find((item) => item.id === id);
      if (index >= 0 && record) records[index] = { ...record, created_at: records[index]?.created_at ?? record.created_at };
    }
  }
  for (const record of page.records) {
    if (record.source === "tool" && !records.some((item) => item.source === "tool" && item.id === record.id)) records.push(record);
  }
  return { records, keys };
}

function prependMessages(current: WorkPaneMessage[], older: WorkPaneMessage[]): WorkPaneMessage[] {
  const seen = new Set(current.map((message) => message.id));
  return [...older.filter((message) => !seen.has(message.id)), ...current];
}

function mergeServerMessages(
  server: WorkPaneMessage[],
  current: WorkPaneMessage[],
  liveIds?: ReadonlySet<string>,
): WorkPaneMessage[] {
  const serverIds = new Set(server.map((message) => message.id));
  const streamingUsers = new Set(
    current
      .filter((message) => message.streaming && message.id.endsWith(":reply"))
      .map((message) => message.id.slice(0, -":reply".length)),
  );
  const liveOnly = current.filter(
    (message) => !serverIds.has(message.id) && (message.streaming || streamingUsers.has(message.id) || Boolean(liveIds?.has(message.id))),
  );
  return [...server, ...liveOnly];
}

function taskTurn(page: ChatHistoryPage): TaskTurnState {
  if (page.turn_state !== "idle" && page.turn_state !== "running" && page.turn_state !== "interrupted") {
    throw new Error(INVALID_PAGE);
  }
  if (typeof page.has_more !== "boolean" || (page.next_before !== null && typeof page.next_before !== "string")) {
    throw new Error(INVALID_PAGE);
  }
  if (page.has_more && page.next_before === null) throw new Error(INVALID_PAGE);
  return page.turn_state;
}

function sendFailure(error: unknown): string {
  if (error instanceof TypeError || !(error instanceof Error)) return CONNECT_FAILED;
  return error.message;
}

function blank(taskId: string, cached?: { messages: WorkPaneMessage[]; messagesLoaded: boolean }): Live {
  const messages = cached?.messages ?? [];
  return {
    taskId,
    messages,
    records: [],
    eventKeys: new Map(),
    history: cached?.messagesLoaded ? (messages.length ? "ready" : "empty") : "loading",
    historyError: "",
    phase: "",
    thinking: "",
    liveTools: [],
    notice: "",
    replying: false,
    canSteer: false,
    earlier: "hidden",
    earlierError: "",
    stopping: false,
  };
}

/**
 * One task thread, `task-chat:<task id>`, sent to `{kind:'task', task_id}`.
 * Turn state, paging and model-switch hints come from the server values only.
 */
export function useWorkTaskConversation({
  taskId,
  detail = null,
  task,
  onGateChanged,
}: TaskConversationInput): WorkConversationProps {
  const sessionId = `task-chat:${taskId}`;
  const identity: WorkIdentity = { kind: "task", taskId, sessionId };
  const taskRef = useRef(taskId);
  taskRef.current = taskId;
  const gen = useRef(0);
  const genTask = useRef(taskId);
  const nextBefore = useRef<string | null>(null);
  const loadingEarlier = useRef(false);
  const sendGen = useRef(0);
  const finalSeen = useRef(false);
  const sending = useRef(false);
  const turnStopped = useRef(false);
  const sendRef = useRef<(text: string) => void>(() => {});
  const restoreDraftRef = useRef<(extra?: string[]) => void>(() => {});
  const steersRef = useRef<Set<() => void>>(new Set());
  const steerUserByReplyRef = useRef<Map<string, string>>(new Map());
  const sseMessageIdsRef = useRef<Set<string>>(new Set());
  const revealRef = useRef<StreamRevealScheduler<ChatStreamDeltaBatch> | null>(null);
  const recoveryRef = useRef<{ timer?: ReturnType<typeof setTimeout>; ctrl?: AbortController } | null>(null);
  if (genTask.current !== taskId) {
    genTask.current = taskId;
    gen.current += 1;
    nextBefore.current = null;
    loadingEarlier.current = false;
    sending.current = false;
    finalSeen.current = false;
    turnStopped.current = false;
    revealRef.current?.cancel();
    steerUserByReplyRef.current.clear();
    sseMessageIdsRef.current.clear();
  }
  const reply = useReplyStream(() => ({ id: taskRef.current, threadId: `task-chat:${taskRef.current}` }));
  const replyRef = useRef(reply);
  replyRef.current = reply;
  const conversation = useWorkConversationState(identity);
  const { store, key: cacheKey } = conversation;
  const cached = store.cached(cacheKey);
  const [live, setLive] = useState(() => blank(taskId, cached));
  if (live.taskId !== taskId) setLive(blank(taskId, cached));
  const liveRef = useRef(live);
  liveRef.current = live.taskId === taskId ? live : blank(taskId, cached);
  const shownDraft = conversation.value.draft;
  const shownStaged = conversation.value.staged;
  const draftRef = useRef(shownDraft);
  const stagedRef = useRef(shownStaged);
  draftRef.current = shownDraft;
  stagedRef.current = shownStaged;
  const setDraft = (next: string | ((value: string) => string)) => {
    const value = typeof next === "function" ? next(draftRef.current) : next;
    draftRef.current = value;
    conversation.setDraft(value);
  };
  const setStaged = (next: string[]) => {
    stagedRef.current = next;
    conversation.setStaged(next);
  };
  const [retry, setRetry] = useState(0);
  const clearRecovery = () => {
    const active = recoveryRef.current;
    if (!active) return;
    if (active.timer !== undefined) clearTimeout(active.timer);
    active.ctrl?.abort();
    recoveryRef.current = null;
  };

  const ensureReveal = () => {
    if (revealRef.current) return revealRef.current;
    revealRef.current = createStreamRevealScheduler<ChatStreamDeltaBatch>(
      mergeChatStreamDeltaBatch,
      (batch) => {
        const activeTaskId = taskRef.current;
        setLive((current) => {
          if (current.taskId !== activeTaskId) return current;
          let nextThinking = current.thinking;
          let changed = false;
          if (batch.thinking) {
            const updatedThinking = appendThinkingDelta(current.thinking, batch.thinking);
            if (updatedThinking !== current.thinking) {
              nextThinking = updatedThinking;
              changed = true;
            }
          }
          let nextMessages = current.messages;
          if (batch.textByMessageId.size > 0) {
            let cloned = false;
            for (const [replyId, chunk] of batch.textByMessageId) {
              if (!chunk) continue;
              const steerUserId = steerUserByReplyRef.current.get(replyId);
              if (steerUserId) {
                const userIdx = nextMessages.findIndex(
                  (m) => m.id === steerUserId && (m.steerState === "queued" || m.steerState === "merging"),
                );
                if (userIdx >= 0) {
                  if (!cloned) { nextMessages = nextMessages.slice(); cloned = true; }
                  nextMessages[userIdx] = { ...nextMessages[userIdx], steerState: undefined };
                  changed = true;
                }
              }
              const idx = nextMessages.findIndex((m) => m.id === replyId);
              if (idx >= 0) {
                if (!cloned) { nextMessages = nextMessages.slice(); cloned = true; }
                nextMessages[idx] = {
                  ...nextMessages[idx],
                  content: nextMessages[idx].content + chunk,
                  ...(steerUserId ? { streaming: true } : {}),
                };
                changed = true;
              } else if (steerUserId) {
                if (!cloned) { nextMessages = nextMessages.slice(); cloned = true; }
                nextMessages.push({
                  id: replyId,
                  role: "assistant",
                  content: chunk,
                  created_at: new Date().toISOString(),
                  streaming: true,
                });
                changed = true;
              }
            }
          }
          if (!changed) return current;
          return { ...current, thinking: nextThinking, messages: nextMessages };
        });
      },
    );
    return revealRef.current;
  };

  useEffect(() => () => {
    revealRef.current?.cancel();
    steerUserByReplyRef.current.clear();
    sseMessageIdsRef.current.clear();
    if (liveRef.current.taskId === taskId && liveRef.current.history !== "loading" && liveRef.current.messages.length > 0) {
      store.cache(cacheKey, { messages: liveRef.current.messages });
    }
    replyRef.current.cancel();
    for (const cancel of [...steersRef.current]) cancel();
    steersRef.current.clear();
    clearRecovery();
    sending.current = false;
    finalSeen.current = false;
    turnStopped.current = false;
  }, [taskId, store, cacheKey]);

  useEffect(() => {
    const ctrl = new AbortController();
    const turn = gen.current;
    const sent = sendGen.current;
    setLive((current) => current.taskId !== taskId ? current : {
      ...current,
      history: store.cached(cacheKey)?.messagesLoaded ? current.history : "loading",
      historyError: "",
    });
    fetchChatHistory(sessionId, { signal: ctrl.signal }).then((page) => {
      if (ctrl.signal.aborted || turn !== gen.current || taskRef.current !== taskId || sent !== sendGen.current) return;
      const state = taskTurn(page);
      const parsed = readTaskHistory(page.messages);
      nextBefore.current = page.has_more ? page.next_before : null;
      setLive((current) => {
        if (current.taskId !== taskId) return current;
        const merged = mergeHistory(current.records, current.eventKeys, parsed);
        const running = state === "running";
        const historyStopped = parsed.records.some((record) => record.source === "task-event" && record.kind === "stopped");
        const baseMessages = !historyStopped && merged.records.some((record) => record.source === "task-event" && record.kind === "stopped")
          ? withStopped(parsed.messages) : parsed.messages;
        const messages = mergeServerMessages(baseMessages, current.messages, sseMessageIdsRef.current);
        return {
          ...current,
          messages,
          records: merged.records,
          eventKeys: merged.keys,
          history: messages.length === 0 && merged.records.length === 0 ? "empty" : "ready",
          historyError: "",
          turnState: state,
          replying: running || sending.current,
          stopping: running ? current.stopping : false,
          notice: running || current.notice !== STOPPING ? current.notice : "",
          earlier: page.has_more ? "ready" : "hidden",
          earlierError: "",
        };
      });
    }).catch((error: unknown) => {
      if (ctrl.signal.aborted || turn !== gen.current || taskRef.current !== taskId) return;
      if (error instanceof Error && error.name === "AbortError") return;
      const reason = error instanceof ForeignConversationError ? error.message : errorText(error);
      setLive((current) => current.taskId !== taskId ? current : {
        ...current,
        history: "error",
        historyError: `${current.messages.length ? "刷新失败：" : ""}${reason}`,
      });
    });
    return () => ctrl.abort();
  }, [taskId, sessionId, retry, store, cacheKey]);

  useEffect(() => {
    const turn = gen.current;
    let alive = true;
    let delayMs = THREAD_RETRY_INITIAL_MS;
    let retryTimer: ReturnType<typeof setTimeout> | undefined;
    let syncCtrl: AbortController | null = null;
    let stopStream: (() => void) | undefined;

    const isActive = () => alive && turn === gen.current && taskRef.current === taskId;

    const handleEvent = (event: SSEEvent) => {
      if (!isActive()) return;
      delayMs = THREAD_RETRY_INITIAL_MS;
      if (event.kind === "chat.message") {
        const p = event.payload;
        if (
          isRecord(p)
          && isString(p.message_id)
          && p.message_id
          && (p.role === "assistant" || p.role === "user")
          && isString(p.content)
        ) {
          const msgId = p.message_id;
          const msgRole = p.role;
          const msgContent = p.content;
          const msgCreatedAt = isString(p.created_at) ? p.created_at : undefined;
          setLive((current) => {
            if (current.taskId !== taskId) return current;
            const idx = current.messages.findIndex((m) => m.id === msgId);
            if (idx < 0 && msgContent.trim().length === 0) return current;
            sseMessageIdsRef.current.add(msgId);
            const messages = idx >= 0
              ? current.messages.map((m, i) => (i === idx ? {
                ...m,
                role: msgRole,
                content: msgContent,
                created_at: msgCreatedAt ?? m.created_at,
                streaming: false,
              } : m))
              : [...current.messages, { id: msgId, role: msgRole, content: msgContent, created_at: msgCreatedAt }];
            return {
              ...current,
              messages,
              history: "ready",
            };
          });
        }
        return;
      }
      if (event.kind !== "agent.tool" && event.kind !== "agent.tool.start" && event.kind !== "task.event") return;
      if (event.kind === "task.event" && asEvent(event.payload)?.kind === "stopped") {
        turnStopped.current = true;
        sending.current = false;
        clearRecovery();
        if (stagedRef.current.length > 0) restoreDraftRef.current();
      }
      setLive((current) => {
        if (current.taskId !== taskId) return current;
        const folded = foldLive(current.records, current.eventKeys, event.kind, event.payload);
        const ended = folded.stopped && !sending.current;
        const nextTools = event.kind === "agent.tool.start"
          ? upsertLiveToolStart(current.liveTools, event.payload)
          : event.kind === "agent.tool"
            ? mergeLiveToolResult(current.liveTools, event.payload)
            : current.liveTools;
        const liveTools = folded.stopped ? settleLiveTools(nextTools) : nextTools;
        return {
          ...current,
          records: folded.records,
          liveTools,
          eventKeys: folded.keys,
          messages: folded.stopped ? withStopped(current.messages) : current.messages,
          replying: ended ? false : current.replying,
          stopping: ended ? false : current.stopping,
          notice: ended && current.notice === STOPPING ? "" : current.notice,
        };
      });
    };

    const syncMissed = () => {
      syncCtrl?.abort();
      const ctrl = new AbortController();
      syncCtrl = ctrl;
      const sent = sendGen.current;
      fetchChatHistory(sessionId, { signal: ctrl.signal }).then((page) => {
        if (ctrl.signal.aborted || !isActive() || sent !== sendGen.current) return;
        const state = taskTurn(page);
        const parsed = readTaskHistory(page.messages);
        nextBefore.current = page.has_more ? page.next_before : null;
        setLive((current) => {
          if (current.taskId !== taskId) return current;
          const merged = mergeHistory(current.records, current.eventKeys, parsed);
          const running = state === "running";
          const historyStopped = parsed.records.some((record) => record.source === "task-event" && record.kind === "stopped");
          const serverMessages = !historyStopped && merged.records.some((record) => record.source === "task-event" && record.kind === "stopped")
            ? withStopped(parsed.messages) : parsed.messages;
          const messages = mergeServerMessages(serverMessages, current.messages, sseMessageIdsRef.current);
          return {
            ...current,
            messages,
            records: merged.records,
            eventKeys: merged.keys,
            history: messages.length === 0 && merged.records.length === 0 ? "empty" : "ready",
            historyError: "",
            turnState: state,
            replying: running || sending.current,
            stopping: running ? current.stopping : false,
            notice: running || current.notice !== STOPPING ? current.notice : "",
            earlier: page.has_more ? "ready" : "hidden",
            earlierError: "",
          };
        });
      }).catch(() => {});
    };

    const connect = (isReconnect: boolean) => {
      if (!isActive()) return;
      if (isReconnect) syncMissed();
      stopStream = streamChatThread(sessionId, handleEvent, () => {
        if (!isActive() || isSessionEnded()) return;
        const wait = delayMs;
        delayMs = Math.min(delayMs * 2, THREAD_RETRY_MAX_MS);
        retryTimer = setTimeout(() => {
          retryTimer = undefined;
          connect(true);
        }, wait);
      });
    };

    connect(false);
    return () => {
      alive = false;
      if (retryTimer !== undefined) {
        clearTimeout(retryTimer);
        retryTimer = undefined;
      }
      syncCtrl?.abort();
      stopStream?.();
    };
  }, [taskId, sessionId]);

  useEffect(() => {
    if (live.taskId !== taskId || live.history === "loading") return;
    if (live.messages.some((message) => message.streaming)) return;
    store.cache(cacheKey, { messages: live.messages });
    const history = historyFrom(live.messages);
    if (history.length) conversation.rememberHistory(history);
  }, [live.taskId, live.history, live.messages, taskId, store, cacheKey]);

  const restoreDraft = (extra: string[] = []) => {
    const list = [...extra, ...stagedRef.current];
    if (list.length === 0) return;
    setDraft((value) => pullBack(list, value));
    setStaged([]);
  };
  restoreDraftRef.current = restoreDraft;

  const applyStream = (current: Live, event: SSEEvent, assistantId: string): Live => {
    if (event.kind === "agent.tool.start" || event.kind === "agent.tool" || event.kind === "task.event") {
      const folded = foldLive(current.records, current.eventKeys, event.kind, event.payload);
      const nextTools = event.kind === "agent.tool.start"
        ? upsertLiveToolStart(current.liveTools, event.payload)
        : event.kind === "agent.tool"
          ? mergeLiveToolResult(current.liveTools, event.payload)
          : current.liveTools;
      const liveTools = folded.stopped ? settleLiveTools(nextTools) : nextTools;
      return {
        ...current,
        records: folded.records,
        liveTools,
        eventKeys: folded.keys,
        messages: folded.stopped ? withStopped(current.messages) : current.messages,
        replying: folded.stopped ? false : current.replying,
        stopping: folded.stopped ? false : current.stopping,
        notice: folded.stopped && current.notice === STOPPING ? "" : current.notice,
      };
    }
    if (event.kind === "answer.thinking") {
      const nextThinking = appendThinkingDelta(current.thinking, event.payload.delta ?? event.payload.text);
      if (nextThinking === current.thinking) return current;
      return { ...current, thinking: nextThinking };
    }
    if (event.kind === "turn.completed" || event.kind === "turn.failed") {
      return { ...current, liveTools: settleLiveTools(current.liveTools) };
    }
    if (event.kind === "answer.delta") {
      const chunk = String(event.payload.text ?? "");
      return {
        ...current,
        messages: current.messages.map((message) => message.id === assistantId
          ? { ...message, content: message.content + chunk } : message),
      };
    }
    if (event.kind === "turn.started") {
      return { ...current, canSteer: event.payload.can_steer === true };
    }
    if (event.kind === "agent.phase") return { ...current, phase: String(event.payload.label ?? "") };
    return current;
  };

  const send = (text: string) => {
    if (!text.trim() || taskRef.current !== taskId) return;
    const turn = gen.current;
    const target: ChatTarget = { kind: "task", task_id: taskId };
    sendGen.current += 1;
    const sendToken = sendGen.current;
    const priorStoppedIds = new Set(
      liveRef.current.records
        .filter((record) => record.source === "task-event" && record.kind === "stopped")
        .map((record) => record.id),
    );
    finalSeen.current = false;
    turnStopped.current = false;
    sending.current = true;
    revealRef.current?.cancel();
    clearRecovery();
    reply.cancel();
    const id = randomId();
    const assistantId = `${id}:reply`;
    const createdAt = new Date().toISOString();
    setLive((current) => ({
      ...current,
      taskId,
      history: current.history === "loading" || current.history === "empty" ? "ready" : current.history,
      notice: "",
      phase: "",
      thinking: "",
      liveTools: [],
      replying: true,
      canSteer: false,
      messages: [
        ...current.messages,
        { id, role: "user", content: text, created_at: createdAt },
        { id: assistantId, role: "assistant", content: "", streaming: true, created_at: createdAt },
      ],
    }));
    const still = { current: () => false };
    reply.start({
      target,
      threadId: sessionId,
      messageId: id,
      text,
      ownerId: taskId,
      isCurrent: still,
      onEvent: (event) => {
        if (turn !== gen.current || taskRef.current !== taskId || !still.current()) return;
        if (event.kind === "answer.delta") {
          const chunk = String(event.payload.text ?? "");
          if (chunk) ensureReveal().push(createTextDelta(assistantId, chunk));
          return;
        }
        if (event.kind === "answer.thinking") {
          const delta = event.payload.delta ?? event.payload.text;
          if (typeof delta === "string" && delta.length > 0) {
            ensureReveal().push(createThinkingDelta(delta));
          }
          return;
        }
        revealRef.current?.flush();
        if (event.kind === "task.event" && asEvent(event.payload)?.kind === "stopped") {
          turnStopped.current = true;
          sending.current = false;
          clearRecovery();
          if (stagedRef.current.length > 0) restoreDraft();
        }
        if (event.kind === "answer.final") {
          clearRecovery();
          finalSeen.current = true;
          sending.current = false;
          const finalText = String(event.payload.text ?? "");
          const outcome = String(event.payload.outcome ?? "answered");
          setLive((current) => ({
            ...current,
            phase: "",
            replying: false,
            canSteer: false,
            stopping: false,
            liveTools: settleLiveTools(current.liveTools),
            notice: current.notice === STOPPING ? "" : current.notice,
            messages: current.messages.map((message) => message.id === assistantId ? {
              ...message,
              content: finalText || message.content || "已完成。",
              streaming: false,
              outcome: outcome === "stopped" || message.outcome === "stopped" ? "stopped" : undefined,
            } : message),
          }));
          const queued = stagedRef.current;
          if (queued.length === 0) return;
          if (outcome === "answered") {
            setStaged([]);
            sendRef.current(joinStaged(queued));
          } else restoreDraft();
          return;
        }
        setLive((current) => current.taskId === taskId ? applyStream(current, event, assistantId) : current);
      },
      onDone: () => {
        if (turn !== gen.current || taskRef.current !== taskId || !still.current()) return;
        revealRef.current?.flush();
        if (finalSeen.current || turnStopped.current) {
          clearRecovery();
          sending.current = false;
          setLive((current) => ({
            ...current,
            replying: false,
            canSteer: false,
            stopping: false,
            phase: "",
            liveTools: settleLiveTools(current.liveTools),
            notice: current.notice === STOPPING ? "" : current.notice,
            messages: current.messages.map((message) => message.id === assistantId ? { ...message, streaming: false } : message),
          }));
          if (turnStopped.current && stagedRef.current.length > 0) restoreDraft();
          return;
        }
        // Stream ended without answer.final: verify server turn_state before clearing replying state.
        const markLost = () => {
          clearRecovery();
          sending.current = false;
          setLive((current) => current.taskId !== taskId ? current : {
            ...current,
            replying: false,
            stopping: false,
            phase: "",
            liveTools: settleLiveTools(current.liveTools),
            notice: STREAM_LOST,
            messages: current.messages.map((message) => message.id === assistantId ? { ...message, streaming: false } : message),
          });
          restoreDraft();
        };
        const pollRecovery = () => {
          if (turn !== gen.current || taskRef.current !== taskId || sendToken !== sendGen.current || turnStopped.current) {
            clearRecovery();
            return;
          }
          clearRecovery();
          const ctrl = new AbortController();
          const stateBox: { timer?: ReturnType<typeof setTimeout>; ctrl?: AbortController } = { ctrl };
          recoveryRef.current = stateBox;
          fetchChatHistory(sessionId, { signal: ctrl.signal }).then((page) => {
            if (ctrl.signal.aborted || turn !== gen.current || taskRef.current !== taskId || sendToken !== sendGen.current || turnStopped.current) return;
            const state = taskTurn(page);
            const parsed = readTaskHistory(page.messages);
            nextBefore.current = page.has_more ? page.next_before : null;
            const userRowIdx = page.messages.findIndex((row) => row.message_id === id);
            const turnStoppedInPage = (userRowIdx >= 0 ? page.messages.slice(userRowIdx + 1) : page.messages).some(
              (row) => row.role === "event"
                && asEvent(parseContent(row.content))?.kind === "stopped"
                && (userRowIdx >= 0 || !priorStoppedIds.has(row.message_id)),
            );
            if (turnStopped.current || turnStoppedInPage) {
              turnStopped.current = true;
              clearRecovery();
              sending.current = false;
              setLive((current) => {
                if (current.taskId !== taskId) return current;
                const merged = mergeHistory(current.records, current.eventKeys, parsed);
                const messages = withStopped(mergeServerMessages(parsed.messages, current.messages, sseMessageIdsRef.current))
                  .map((message) => message.id === assistantId ? { ...message, streaming: false } : message);
                return {
                  ...current,
                  messages,
                  records: merged.records,
                  eventKeys: merged.keys,
                  turnState: state,
                  replying: false,
                  stopping: false,
                  phase: "",
                  notice: current.notice === STOPPING ? "" : current.notice,
                  earlier: page.has_more ? "ready" : "hidden",
                  earlierError: "",
                };
              });
              if (stagedRef.current.length > 0) restoreDraft();
              return;
            }
            if (state === "running") {
              setLive((current) => {
                if (current.taskId !== taskId) return current;
                const merged = mergeHistory(current.records, current.eventKeys, parsed);
                return {
                  ...current,
                  messages: mergeServerMessages(parsed.messages, current.messages, sseMessageIdsRef.current),
                  records: merged.records,
                  eventKeys: merged.keys,
                  turnState: state,
                  replying: true,
                  earlier: page.has_more ? "ready" : "hidden",
                  earlierError: "",
                };
              });
              stateBox.timer = setTimeout(pollRecovery, REPLY_RECOVERY_POLL_MS);
              return;
            }
            const userIdx = parsed.messages.findIndex((message) => message.id === id);
            const persistedReply = parsed.messages.find((message) => message.id === assistantId && message.role === "assistant")
              ?? (userIdx >= 0 ? parsed.messages.slice(userIdx + 1).find((message) => message.role === "assistant") : undefined);
            clearRecovery();
            sending.current = false;
            if (persistedReply) {
              setLive((current) => {
                if (current.taskId !== taskId) return current;
                const merged = mergeHistory(current.records, current.eventKeys, parsed);
                const historyStopped = parsed.records.some((record) => record.source === "task-event" && record.kind === "stopped");
                const messages = !historyStopped && merged.records.some((record) => record.source === "task-event" && record.kind === "stopped")
                  ? withStopped(parsed.messages) : parsed.messages;
                return {
                  ...current,
                  messages,
                  records: merged.records,
                  eventKeys: merged.keys,
                  history: messages.length === 0 && merged.records.length === 0 ? "empty" : "ready",
                  historyError: "",
                  turnState: state,
                  replying: false,
                  stopping: false,
                  phase: "",
                  notice: current.notice === STOPPING ? "" : current.notice,
                  earlier: page.has_more ? "ready" : "hidden",
                  earlierError: "",
                };
              });
              if (stagedRef.current.length > 0) restoreDraft();
              return;
            }
            setLive((current) => {
              if (current.taskId !== taskId) return current;
              const merged = mergeHistory(current.records, current.eventKeys, parsed);
              return {
                ...current,
                records: merged.records,
                eventKeys: merged.keys,
                turnState: state,
                replying: false,
                stopping: false,
                phase: "",
                notice: STREAM_LOST,
                messages: current.messages.map((message) => message.id === assistantId ? { ...message, streaming: false } : message),
              };
            });
            restoreDraft();
          }).catch(() => {
            if (ctrl.signal.aborted || turn !== gen.current || taskRef.current !== taskId || sendToken !== sendGen.current || turnStopped.current) return;
            markLost();
          });
        };
        pollRecovery();
      },
      onError: (error) => {
        if (turn !== gen.current || taskRef.current !== taskId || !still.current()) return;
        revealRef.current?.cancel();
        sending.current = false;
        setLive((current) => ({
          ...current,
          replying: false,
          phase: "",
          notice: sendFailure(error),
          messages: current.messages.filter((message) => message.id !== id && message.id !== assistantId),
        }));
        restoreDraft([text]);
      },
    });
  };
  sendRef.current = send;

  const steerUnavailable = () => {
    if (taskRef.current !== taskId) return;
    if (draftRef.current.trim()) {
      setStaged(prioritizeFront(stagedRef.current, draftRef.current));
      setDraft("");
    }
    const msg = steerFallbackNotice(isExplicitEnglish() ? "en" : "zh");
    setLive((current) => (current.taskId === taskId ? { ...current, notice: msg } : current));
  };

  const steer = (text: string, rollback: SteerRollback) => {
    if (!text.trim() || taskRef.current !== taskId) return;
    const turn = gen.current;
    const steerId = randomId();
    const replyId = `${steerId}:reply`;
    steerUserByReplyRef.current.set(replyId, steerId);
    const createdAt = new Date().toISOString();
    const isCurrent = () => turn === gen.current && taskRef.current === taskId;
    setLive((current) => (current.taskId !== taskId ? current : {
      ...current,
      notice: "",
      messages: [
        ...current.messages,
        { id: steerId, role: "user", content: text, created_at: createdAt, steerState: "merging" },
      ],
    }));
    let cancel!: () => void;
    cancel = startSteer({
      target: { kind: "task", task_id: taskId },
      threadId: sessionId,
      messageId: steerId,
      text,
      isCurrent,
      onState: (state) => {
        revealRef.current?.flush();
        setLive((current) => (current.taskId !== taskId ? current : {
          ...current,
          messages: current.messages.map((m) => (m.id === steerId ? { ...m, steerState: state } : m)),
        }));
      },
      onDelta: (chunk) => {
        if (chunk) ensureReveal().push(createTextDelta(replyId, chunk));
      },
      onFinal: (finalText, outcome, state) => {
        revealRef.current?.flush();
        setLive((current) => {
          if (current.taskId !== taskId) return current;
          const updated = current.messages.map((m) => (
            m.id === steerId && state !== "merged" ? { ...m, steerState: undefined } : m
          ));
          const hasReply = updated.some((m) => m.id === replyId);
          const finalRow: WorkPaneMessage = {
            id: replyId,
            role: "assistant",
            content: finalText || (outcome === "stopped" ? "" : "已完成。"),
            created_at: new Date().toISOString(),
            streaming: false,
            outcome: outcome === "stopped" ? "stopped" : undefined,
          };
          return {
            ...current,
            messages: hasReply
              ? updated.map((m) => (m.id === replyId ? { ...finalRow, content: finalText || m.content || finalRow.content, created_at: m.created_at ?? finalRow.created_at } : m))
              : [...updated, finalRow],
          };
        });
      },
      onStreamEnd: (seenFinal) => {
        revealRef.current?.flush();
        steerUserByReplyRef.current.delete(replyId);
        steersRef.current.delete(cancel);
        setLive((current) => {
          if (current.taskId !== taskId) return current;
          return {
            ...current,
            messages: current.messages.map((m) => {
              if (m.id === replyId && m.streaming) return { ...m, streaming: false };
              if (m.id === steerId && !seenFinal && !current.messages.some((r) => r.id === replyId)) {
                return { ...m, steerState: "disconnected" };
              }
              return m;
            }),
          };
        });
      },
      onError: (error) => {
        revealRef.current?.flush();
        steerUserByReplyRef.current.delete(replyId);
        steersRef.current.delete(cancel);
        const stillReplying = liveRef.current.replying;
        const refused = isSteerRefused(error);
        const nextInput = refused
          ? prioritizeSteerFallback(rollback, stagedRef.current, draftRef.current, stillReplying)
          : restoreSteerInput(rollback, stagedRef.current, draftRef.current, stillReplying);
        setStaged(nextInput.staged);
        setDraft(nextInput.draft);
        setLive((current) => (current.taskId !== taskId ? current : {
          ...current,
          canSteer: refused ? false : current.canSteer,
          notice: refused ? steerFallbackNotice(isExplicitEnglish() ? "en" : "zh") : sendFailure(error),
          messages: current.messages.filter((m) => m.id !== steerId && m.id !== replyId),
        }));
      },
    });
    steersRef.current.add(cancel);
  };

  const stop = () => {
    const turn = gen.current;
    const current = liveRef.current;
    if (current.taskId !== taskId || current.stopping || !current.replying) return;
    const user = [...current.messages].reverse().find((message) => message.role === "user");
    if (!user) return;
    setLive((state) => state.taskId === taskId ? { ...state, stopping: true, notice: STOPPING } : state);
    void stopChatReply(user.id).then((result) => {
      if (turn !== gen.current || taskRef.current !== taskId) return;
      const accepted = result.state === "stopping" || result.state === "already_stopping";
      setLive((state) => state.taskId !== taskId ? state : {
        ...state,
        stopping: accepted,
        notice: accepted ? STOPPING : result.state,
      });
    }).catch((error: unknown) => {
      if (turn !== gen.current || taskRef.current !== taskId) return;
      setLive((state) => state.taskId !== taskId ? state : { ...state, stopping: false, notice: errorText(error) });
    });
  };

  const loadEarlier = () => {
    const before = nextBefore.current;
    if (!before || loadingEarlier.current) return;
    const turn = gen.current;
    loadingEarlier.current = true;
    setLive((current) => current.taskId === taskId ? { ...current, earlier: "loading", earlierError: "" } : current);
    fetchChatHistory(sessionId, { before }).then((page) => {
      if (turn !== gen.current || taskRef.current !== taskId) return;
      const state = taskTurn(page);
      const parsed = readTaskHistory(page.messages);
      nextBefore.current = page.has_more ? page.next_before : null;
      setLive((current) => {
        if (current.taskId !== taskId) return current;
        const merged = prependRecords(current.records, current.eventKeys, parsed);
        const running = state === "running" || sending.current;
        return {
          ...current,
          messages: prependMessages(current.messages, parsed.messages),
          records: merged.records,
          eventKeys: merged.keys,
          turnState: state,
          replying: running,
          stopping: state === "running" ? current.stopping : false,
          notice: state === "running" || current.notice !== STOPPING ? current.notice : "",
          earlier: page.has_more ? "ready" : "hidden",
          earlierError: "",
        };
      });
    }).catch((error: unknown) => {
      if (turn !== gen.current || taskRef.current !== taskId) return;
      setLive((current) => current.taskId !== taskId ? current : {
        ...current,
        earlier: "error",
        earlierError: errorText(error),
      });
    }).finally(() => {
      if (turn === gen.current) loadingEarlier.current = false;
    });
  };

  const view = live.taskId === taskId ? live : liveRef.current;
  const stopId = view.replying ? [...view.messages].reverse().find((message) => message.role === "user")?.id : undefined;
  return {
    identity,
    canSend: true,
    detail,
    task,
    onGateChanged,
    messages: view.messages,
    records: view.records,
    history: view.history,
    historyError: view.historyError,
    onRetry: () => setRetry((value) => value + 1),
    phase: view.phase,
    thinking: view.thinking,
    liveTools: view.liveTools,
    replying: view.replying,
    draft: shownDraft,
    onDraft: setDraft,
    staged: shownStaged,
    onStaged: setStaged,
    inputHistory: conversation.value.history,
    onSend: (text) => {
      setDraft("");
      send(text);
    },
    onStop: () => { stop(); },
    notice: view.notice || undefined,
    canStop: view.replying && !!stopId && !view.stopping,
    canSteer: view.replying && view.canSteer,
    onSteer: steer,
    onSteerUnavailable: steerUnavailable,
    earlier: view.earlier,
    earlierError: view.earlierError,
    onLoadEarlier: loadEarlier,
    turnState: view.turnState,
    banner: view.turnState === "interrupted" ? INTERRUPTED : undefined,
  };
}
