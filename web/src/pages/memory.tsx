import { useCallback, useEffect, useMemo, useState } from "react";
import { ArrowLeft, Loader2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { ConfirmDialog } from "@/components/confirm-dialog";
import { LABEL, SELECT } from "@/components/registry-ui";
import {
  memoryConfirm, memoryConfirmMany, memoryDelete, memoryEdit, memoryGet, memoryList, memoryReject, memoryRetry,
  memoryRevive, memorySettingsGet,
  type MemoryBatchItem, type MemoryCandidate, type MemoryChange, type MemoryDetail, type MemorySettingsView,
} from "@/lib/memory";
import { useLocale, type Locale } from "@/lib/i18n";
import { startRealtimeTopic } from "@/lib/polling";
import { errorText } from "@/lib/use-action";
import { V1Error } from "@/lib/v1";
import { cn } from "@/lib/utils";

const SETTINGS_LINK = "#settings/vault";
const TEXTAREA = "w-full rounded-md border border-input bg-transparent p-3 font-mono text-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const STALE = {
  zh: "打开之后内容改过，请看新版本。",
  en: "This candidate changed after you opened it. Review the latest version.",
} as const;
const DISABLED = {
  zh: "记忆写入没有打开，所以不能做这个操作。",
  en: "Memory writing is turned off, so this action is unavailable.",
} as const;

const KIND_LABELS: Record<Locale, Record<string, string>> = {
  zh: {
    preference: "偏好", feedback: "反馈", decision: "决定", lesson: "经验", fact: "事实", commitment: "承诺",
    person: "人物", project: "项目",
  },
  en: {
    preference: "Preference", feedback: "Feedback", decision: "Decision", lesson: "Lesson", fact: "Fact", commitment: "Commitment",
    person: "Person", project: "Project",
  },
};
const SOURCE_LABELS: Record<Locale, Record<string, string>> = {
  zh: { manager_turn: "对话", task: "任务", lead: "线索" },
  en: { manager_turn: "conversation", task: "task", lead: "lead" },
};
const STATE_LABELS: Record<Locale, Record<string, string>> = {
  zh: {
    drafting: "起草中", pending: "待确认", confirmed: "已确认，等待写入", writing: "写入中", written: "已写入",
    rejected: "已驳回", expired: "已过期", conflict: "冲突", blocked: "受阻", dropped: "已丢弃",
  },
  en: {
    drafting: "Drafting", pending: "Pending", confirmed: "Confirmed, queued to write", writing: "Writing", written: "Written",
    rejected: "Rejected", expired: "Expired", conflict: "Conflict", blocked: "Blocked", dropped: "Dropped",
  },
};
/** What a blocked or conflicting candidate's reason means, and what the operator can do about it. */
const REASON_LABELS: Record<Locale, Record<string, string>> = {
  zh: {
    base_changed: "要改的笔记在提议之后被改过，原来的整篇替换对不上了。驳回它，等重新提议。",
    anchor_missing: "要追加或替换的那一行在笔记里找不到了。驳回它，等重新提议。",
    target_changed: "写入的目标变了，这份提议对不上。驳回它，等重新提议。",
    vault_problem: "知识库的设置现在有问题。到设置里按「检查」，修好后点重试。",
    not_git: "知识库不在 git 仓库里。修好后点重试。",
    detached_head: "知识库主检出处在分离 HEAD。切回分支后点重试。",
    branch_mismatch: "知识库主检出不在设置里的分支上。切回去后点重试。",
    operation_in_progress: "知识库主检出里有别的 git 操作还没做完。做完后点重试。",
    dirty_target: "目标文件有没提交的改动。先提交或还原它，再点重试。",
    hook_rejected: "git 钩子拒绝了这次提交。处理钩子的问题后点重试。",
    git_failed: "git 命令失败。到设置里按「检查」，修好后点重试。",
    git_timeout: "git 命令超时。稍后点重试。",
    commit_mismatch: "提交的内容和确认的不一致，没有记为已写入。检查仓库后点重试。",
    worktree_failed: "没能建出写入用的 worktree。到设置里按「检查」，修好后点重试。",
    interrupted: "写入被服务重启打断了好几次。检查仓库后点重试。",
    draft_failed: "起草失败了。",
  },
  en: {
    base_changed: "The target note changed after this proposal was drafted, so the full-note replacement no longer matches. Reject it and wait for a new proposal.",
    anchor_missing: "The line to append under or replace can no longer be found in the note. Reject it and wait for a new proposal.",
    target_changed: "The target destination changed and this proposal no longer matches. Reject it and wait for a new proposal.",
    vault_problem: "There is a problem with the vault configuration. Run Check in Settings, fix it, then click Retry.",
    not_git: "The vault is not inside a git repository. Fix it, then click Retry.",
    detached_head: "The vault main checkout is on a detached HEAD. Switch back to a branch, then click Retry.",
    branch_mismatch: "The vault main checkout is not on the configured branch. Switch back, then click Retry.",
    operation_in_progress: "Another git operation is still in progress in the vault checkout. Finish it, then click Retry.",
    dirty_target: "The target file has uncommitted changes. Commit or revert them, then click Retry.",
    hook_rejected: "A git hook rejected this commit. Resolve the hook issue, then click Retry.",
    git_failed: "The git command failed. Run Check in Settings, fix it, then click Retry.",
    git_timeout: "The git command timed out. Try Retry again shortly.",
    commit_mismatch: "The committed content did not match what was confirmed, so it was not marked written. Inspect the repo and click Retry.",
    worktree_failed: "Failed to create a worktree for writing. Run Check in Settings, fix it, then click Retry.",
    interrupted: "Writing was interrupted multiple times by service restarts. Inspect the repo and click Retry.",
    draft_failed: "Drafting failed.",
  },
};
const DIFF_PROBLEM_LABELS: Record<Locale, Record<string, string>> = {
  zh: {
    not_configured: "记忆写入还没有配置。",
    vault_problem: "知识库的设置现在有问题。",
    base_changed: "要改的笔记在提议之后被改过。",
    anchor_missing: "要追加或替换的那一行在笔记里找不到了。",
    unreadable: "读不了知识库里的文件。",
  },
  en: {
    not_configured: "Memory writing is not configured yet.",
    vault_problem: "There is a problem with the vault configuration.",
    base_changed: "The target note was modified after this proposal was made.",
    anchor_missing: "The anchor line to append under or replace is missing from the note.",
    unreadable: "Could not read the file in the vault.",
  },
};
const EVENT_LABELS: Record<Locale, Record<string, string>> = {
  zh: {
    propose: "提议", draft: "起草", edit: "编辑", push: "推送", confirm: "确认", reject: "驳回", expire: "过期",
    revive: "恢复", claim: "开始写入", write: "写入完成", conflict: "冲突", block: "受阻", retry: "重试",
    recover: "恢复写入", redraft: "重新起草", drop: "丢弃", merge: "合并",
  },
  en: {
    propose: "Proposed", draft: "Drafted", edit: "Edited", push: "Pushed", confirm: "Confirmed", reject: "Rejected", expire: "Expired",
    revive: "Revived", claim: "Write started", write: "Written", conflict: "Conflict", block: "Blocked", retry: "Retried",
    recover: "Recovered write", redraft: "Redrafted", drop: "Dropped", merge: "Merged",
  },
};
const OP_LABELS: Record<Locale, Record<string, string>> = {
  zh: {
    create_note: "新建笔记", replace_note: "替换整篇笔记", append_line: "追加一行", replace_line: "改一行",
  },
  en: {
    create_note: "Create note", replace_note: "Replace note", append_line: "Append line", replace_line: "Replace line",
  },
};

interface Group { id: string; title: { zh: string; en: string }; hint?: { zh: string; en: string }; states: string[] }
const GROUPS: Group[] = [
  { id: "pending", title: { zh: "待确认", en: "Pending confirmation" }, states: ["pending"] },
  {
    id: "stuck",
    title: { zh: "受阻与冲突", en: "Blocked & conflicts" },
    hint: { zh: "这些没有写进知识库，要你处理。", en: "These were not written to the vault and need your action." },
    states: ["blocked", "conflict"],
  },
  { id: "writing", title: { zh: "写入中", en: "Writing" }, states: ["confirmed", "writing"] },
  { id: "drafting", title: { zh: "起草中", en: "Drafting" }, states: ["drafting"] },
  {
    id: "expired",
    title: { zh: "已过期", en: "Expired" },
    hint: { zh: "超过期限没人确认。恢复后重新进入待确认。", en: "Expired without confirmation. Revive to move back to pending." },
    states: ["expired"],
  },
  { id: "written", title: { zh: "已写入", en: "Written" }, states: ["written"] },
  { id: "closed", title: { zh: "已驳回或丢弃", en: "Rejected or dropped" }, states: ["rejected", "dropped"] },
];

function relativeTime(iso: string | null, locale: Locale): string {
  if (!iso) return "—";
  const delta = new Date(iso).getTime() - Date.now();
  if (!Number.isFinite(delta)) return "—";
  const past = delta < 0;
  const minutes = Math.round(Math.abs(delta) / 60000);
  if (locale === "zh") {
    const text = minutes < 1 ? "不到 1 分钟" : minutes < 60 ? `${minutes} 分钟` : minutes < 1440
      ? `${Math.round(minutes / 60)} 小时` : `${Math.round(minutes / 1440)} 天`;
    return past ? `${text}前` : `${text}后`;
  }
  const text = minutes < 1 ? "under 1 min" : minutes < 60 ? `${minutes} min` : minutes < 1440
    ? `${Math.round(minutes / 60)} h` : `${Math.round(minutes / 1440)} d`;
  return past ? `${text} ago` : `in ${text}`;
}

function flagWords(item: Pick<MemoryCandidate, "untrusted" | "flagged" | "hard_rule">, locale: Locale, largeRemoval = false): string[] {
  if (locale === "zh") {
    return [
      ...(item.untrusted ? ["来自消息"] : []),
      ...(item.flagged ? ["有指令"] : []),
      ...(largeRemoval ? ["大段删除"] : []),
      ...(item.hard_rule ? ["硬规则"] : []),
    ];
  }
  return [
    ...(item.untrusted ? ["From message"] : []),
    ...(item.flagged ? ["Has instructions"] : []),
    ...(largeRemoval ? ["Large removal"] : []),
    ...(item.hard_rule ? ["Hard rule"] : []),
  ];
}

const shortHash = (hash: string | null) => (hash ? hash.slice(0, 8) : "—");

/** The 409 of a confirm or edit: the candidate changed after the page rendered it. */
function staleOrText(err: unknown, locale: Locale): string {
  if (err instanceof V1Error && err.status === 409) {
    return locale === "zh"
      ? `${STALE.zh}${err.message ? `（${err.message}）` : ""}`
      : `${STALE.en}${err.message ? ` (${err.message})` : ""}`;
  }
  return errorText(err);
}

export function MemoryPage({ sub = "", onNavigate }: { sub?: string; onNavigate?: (sub: string) => void }) {
  const { locale, tx } = useLocale();
  const selected = decodeURIComponent(sub.split("/")[0] ?? "");
  const [view, setView] = useState<MemorySettingsView | null>(null);
  const [viewError, setViewError] = useState("");
  const [filter, setFilter] = useState("open");
  const [items, setItems] = useState<MemoryCandidate[] | null>(null);
  const [more, setMore] = useState(false);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [checked, setChecked] = useState<Set<string>>(new Set());
  const [results, setResults] = useState<Record<string, { ok: boolean; text: string }>>({});
  const [batchBusy, setBatchBusy] = useState(false);
  const [batchError, setBatchError] = useState("");

  const reload = useCallback(() => setAttempt((n) => n + 1), []);

  useEffect(() => {
    let live = true;
    memorySettingsGet().then(
      (value) => { if (live) { setView(value); setViewError(""); } },
      (err: unknown) => { if (live) setViewError(errorText(err)); },
    );
    return () => { live = false; };
  }, [attempt]);

  useEffect(() => {
    let live = true;
    memoryList({ state: filter, limit: 100 }).then(
      (page) => {
        if (!live) return;
        setItems(page.candidates);
        setMore(page.more);
        setError("");
        // A row that left the pending group cannot stay ticked.
        setChecked((now) => new Set([...now].filter((id) => page.candidates.some((c) => c.id === id && c.state === "pending"))));
      },
      (err: unknown) => { if (live) { setError(errorText(err)); setItems(null); } },
    );
    return () => { live = false; };
  }, [filter, attempt]);

  // The writer commits after the confirmation, on its own clock: follow the rows it has not finished.
  const hasPendingWrite = Boolean(items?.some((item) => item.state === "confirmed" || item.state === "writing"));
  useEffect(() => {
    if (!hasPendingWrite) return;
    return startRealtimeTopic(["memory.changed"], () => {
      reload();
    }, { immediate: false, fallbackPollMs: 3000 });
  }, [hasPendingWrite, reload]);

  const canAct = view?.enabled === true;
  const grouped = useMemo(() => GROUPS.map((group) => ({
    group, rows: (items ?? []).filter((item) => group.states.includes(item.state)),
  })).filter(({ rows }) => rows.length > 0), [items]);
  const other = (items ?? []).filter((item) => !GROUPS.some((g) => g.states.includes(item.state)));

  const toggle = (id: string) => setChecked((now) => {
    const next = new Set(now);
    if (!next.delete(id)) next.add(id);
    return next;
  });

  const confirmChecked = async () => {
    const picked = (items ?? []).filter((item) => checked.has(item.id) && item.content_hash);
    if (!picked.length) return;
    setBatchBusy(true);
    setBatchError("");
    try {
      const answers = await memoryConfirmMany(picked.map((item) => ({ candidate: item.id, content_hash: item.content_hash! })));
      const next: Record<string, { ok: boolean; text: string }> = {};
      answers.forEach((answer: MemoryBatchItem) => {
        next[answer.candidate] = answer.ok
          ? { ok: true, text: tx("已确认，等待写入", "Confirmed, queued to write") }
          : {
            ok: false,
            text: answer.error?.code === "conflict"
              ? `${STALE[locale]}${answer.error.message ? (locale === "zh" ? answer.error.message : ` ${answer.error.message}`) : ""}`
              : answer.error?.message ?? tx("没有确认", "Not confirmed"),
          };
      });
      setResults(next);
      setChecked(new Set());
      reload();
    } catch (err) {
      setBatchError(staleOrText(err, locale));
    } finally {
      setBatchBusy(false);
    }
  };

  const open = (id: string) => onNavigate?.(id);

  return (
    <div className="mx-auto max-w-6xl space-y-5 p-6 max-sm:p-4">
      <div className="space-y-1">
        <h1 className="text-xl font-semibold">{tx("记忆", "Memory")}</h1>
        <p className="text-sm text-muted-foreground">
          {tx(
            "待你确认的、要写进知识库的记忆。确认之前不会写任何文件。各 Bot 独立的四层运行记忆与一键撤回可在 ",
            "Proposed memories waiting for your confirmation before writing to the vault. No files are written until confirmed. Manage per-Bot 4-tier operational memory and 1-click Undo in ",
          )}
          <a className="text-primary underline" href="#employee">{tx("Bot 工作台 → 运行记忆", "Bot Studio → Bot Memory")}</a>
          {tx(" 中管理。", ".")}
        </p>
      </div>

      {viewError ? (
        <p role="alert" className="text-sm text-destructive">{tx(`读不到记忆写入的设置：${viewError}`, `Could not load memory writing settings: ${viewError}`)}</p>
      ) : view && !view.configured ? (
        <p role="status" data-state="not-configured" className="text-sm">
          {tx("记忆写入还没有配置，下面的操作都不可用。", "Memory writing is not configured yet; the actions below are disabled. ")}
          <a className="text-primary underline" href={SETTINGS_LINK}>{tx("去设置里配置", "Configure in Settings")}</a>
          {tx("。", ".")}
        </p>
      ) : view && !view.enabled ? (
        <p role="status" data-state="off" className="text-sm">
          {tx("记忆写入已配置但没有打开，下面的操作都不可用。", "Memory writing is configured but turned off; the actions below are disabled. ")}
          <a className="text-primary underline" href={SETTINGS_LINK}>{tx("去设置里打开", "Enable in Settings")}</a>
          {tx("。", ".")}
        </p>
      ) : null}
      {view?.problem && (
        <p role="alert" className="break-words text-sm text-destructive">
          {tx(`记忆写入的设置现在有问题，写入会受阻：${view.problem}。`, `There is a problem with memory writing settings; writes will be blocked: ${view.problem}. `)}
          <a className="underline" href={SETTINGS_LINK}>{tx("去设置里检查", "Check in Settings")}</a>
          {tx("。", ".")}
        </p>
      )}

      <div className="grid gap-5 lg:grid-cols-[minmax(0,1fr)_minmax(0,1.3fr)]">
        <div className={cn("min-w-0 space-y-4", selected && "max-lg:hidden")}>
          <div className="flex flex-wrap items-end gap-3">
            <div className="space-y-1.5">
              <label htmlFor="memory-filter" className={LABEL}>{tx("显示", "Show")}</label>
              <select id="memory-filter" className={cn(SELECT, "w-44")} value={filter} onChange={(e) => { setItems(null); setFilter(e.target.value); }}>
                <option value="open">{tx("还没写完的", "Open")}</option>
                <option value="all">{tx("全部", "All")}</option>
              </select>
            </div>
            <Button type="button" variant="outline" onClick={reload}>{tx("刷新", "Refresh")}</Button>
            <Button type="button" disabled={!canAct || batchBusy || checked.size === 0} onClick={() => void confirmChecked()}
                    title={canAct ? undefined : DISABLED[locale]}>
              {batchBusy && <Loader2 className="h-4 w-4 animate-spin motion-reduce:animate-none" aria-hidden="true" />}
              {tx("确认所选", "Confirm selected")}
              {checked.size ? (locale === "zh" ? `（${checked.size}）` : ` (${checked.size})`) : ""}
            </Button>
          </div>
          {batchError && <p role="alert" className="break-words text-sm text-destructive">{batchError}</p>}

          {error ? (
            <p role="alert" className="flex flex-wrap items-center gap-2 text-sm text-destructive">
              {tx(`读不到记忆列表：${error}`, `Could not load memory list: ${error}`)}
              <Button type="button" size="sm" variant="outline" onClick={reload}>{tx("重试", "Retry")}</Button>
            </p>
          ) : items === null ? (
            <p role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
              <Loader2 className="h-4 w-4 animate-spin motion-reduce:animate-none" aria-hidden="true" />
              {tx("加载中…", "Loading…")}
            </p>
          ) : items.length === 0 ? (
            <p role="status" className="text-sm text-muted-foreground">
              {filter === "open" ? tx("现在没有待处理的记忆。", "No open memories right now.") : tx("还没有任何记忆提议。", "No memory proposals yet.")}
            </p>
          ) : (
            <>
              {grouped.map(({ group, rows }) => (
                <section key={group.id} aria-labelledby={`memory-group-${group.id}`} className="space-y-2">
                  <h2 id={`memory-group-${group.id}`} className="text-sm font-semibold">
                    {group.title[locale]}<span className="ml-2 font-normal text-muted-foreground">{rows.length}</span>
                  </h2>
                  {group.hint && <p className="text-xs text-muted-foreground">{group.hint[locale]}</p>}
                  <ul className="divide-y divide-border rounded-lg border border-border bg-card">
                    {rows.map((item) => (
                      <Row key={item.id} item={item} active={item.id === selected} checked={checked.has(item.id)}
                           canAct={canAct} result={results[item.id]} onToggle={() => toggle(item.id)} onOpen={() => open(item.id)} />
                    ))}
                  </ul>
                </section>
              ))}
              {other.length > 0 && (
                <section aria-label={tx("其他", "Other")} className="space-y-2">
                  <h2 className="text-sm font-semibold">{tx("其他", "Other")}</h2>
                  <ul className="divide-y divide-border rounded-lg border border-border bg-card">
                    {other.map((item) => (
                      <Row key={item.id} item={item} active={item.id === selected} checked={false} canAct={false}
                           result={results[item.id]} onToggle={() => {}} onOpen={() => open(item.id)} />
                    ))}
                  </ul>
                </section>
              )}
              {more && <p role="status" className="text-xs text-muted-foreground">{tx("还有更早的没有显示。", "Older entries are not shown.")}</p>}
            </>
          )}
        </div>

        <div className={cn("min-w-0", !selected && "max-lg:hidden")}>
          {selected ? (
            <Detail key={selected} id={selected} tick={attempt} canAct={canAct} onBack={() => open("")} onChanged={reload} />
          ) : (
            <p className="rounded-lg border border-dashed border-border p-6 text-sm text-muted-foreground">
              {tx("选一条看改动、出处和历史。", "Select an item to view changes, sources, and history.")}
            </p>
          )}
        </div>
      </div>
    </div>
  );
}

function Row({ item, active, checked, canAct, result, onToggle, onOpen }: {
  item: MemoryCandidate; active: boolean; checked: boolean; canAct: boolean;
  result?: { ok: boolean; text: string }; onToggle: () => void; onOpen: () => void;
}) {
  const { locale, tx } = useLocale();
  const flags = flagWords(item, locale);
  const reason = item.reason ? REASON_LABELS[locale][item.reason] : null;
  const sourceWord = SOURCE_LABELS[locale][item.source_kind] ?? item.source_kind;
  return (
    <li className={cn("flex items-start gap-3 p-3", active && "bg-primary/5")}>
      {item.state === "pending" && (
        <label className="-m-1 flex h-6 w-6 shrink-0 items-center justify-center pointer-coarse:m-0 pointer-coarse:h-11 pointer-coarse:w-11">
          <input type="checkbox" checked={checked} disabled={!canAct} onChange={onToggle}
                 aria-label={tx(`选择 ${item.id}`, `Select ${item.id}`)} className="h-4 w-4 pointer-coarse:h-6 pointer-coarse:w-6" />
        </label>
      )}
      <div className="min-w-0 flex-1 space-y-1">
        <button type="button" onClick={onOpen} aria-current={active ? "true" : undefined}
                className="block w-full min-w-0 text-left text-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11">
          <span className="font-mono text-xs text-muted-foreground">{item.id}</span>{" "}
          <Badge variant="outline">{KIND_LABELS[locale][item.kind] ?? item.kind}</Badge>{" "}
          <span className="break-words font-medium">{item.title || item.statement}</span>
        </button>
        <p className="break-all text-xs text-muted-foreground">
          {item.note_path ? `${item.note_path} · ` : ""}
          {locale === "zh"
            ? `来自${sourceWord}${item.sources_total > 1 ? `等 ${item.sources_total} 处` : ""}`
            : `From ${sourceWord}${item.sources_total > 1 ? ` (${item.sources_total} sources)` : ""}`}
          {" · "}
          {relativeTime(item.created_at, locale)}
        </p>
        <div className="flex flex-wrap items-center gap-1.5">
          <Badge variant={item.state === "blocked" || item.state === "conflict" ? "destructive" : item.state === "pending" ? "warning" : "outline"}>
            {STATE_LABELS[locale][item.state] ?? item.state}
          </Badge>
          {flags.map((flag) => <Badge key={flag} variant="warning">{flag}</Badge>)}
        </div>
        {reason && (item.state === "blocked" || item.state === "conflict") && (
          <p className="break-words text-xs">{reason}</p>
        )}
        {result && (
          <p role="status" data-result={result.ok ? "ok" : "failed"}
             className={cn("break-words text-xs", result.ok ? "text-success" : "text-destructive")}>
            {result.ok ? "✓ " : "✗ "}{result.text}
          </p>
        )}
      </div>
    </li>
  );
}

type Pending = "reject" | "delete" | null;

function Detail({ id, tick, canAct, onBack, onChanged }: { id: string; tick: number; canAct: boolean; onBack: () => void; onChanged: () => void }) {
  const { locale, tx } = useLocale();
  const [detail, setDetail] = useState<MemoryDetail | null>(null);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState("");
  const [notice, setNotice] = useState("");
  const [ask, setAsk] = useState<Pending>(null);
  const [reason, setReason] = useState("");
  // The draft and the hash of the version it was made from are frozen together when editing starts.
  const [drafts, setDrafts] = useState<{ base: string; changes: MemoryChange[] } | null>(null);
  const [lostDraft, setLostDraft] = useState<MemoryChange[] | null>(null);

  useEffect(() => {
    let live = true;
    memoryGet(id).then(
      (value) => { if (live) { setDetail(value); setError(""); } },
      (err: unknown) => { if (live) setError(errorText(err)); },
    );
    return () => { live = false; };
  }, [id, attempt, tick]);

  const failed = (err: unknown) => {
    setActionError(err instanceof V1Error && err.status === 403
      ? `${DISABLED[locale]}${err.message ? (locale === "zh" ? err.message : ` ${err.message}`) : ""}`
      : staleOrText(err, locale));
    if (err instanceof V1Error && err.status === 409 && drafts) {
      // Someone changed it after the draft's version: show the new version, keep the unsaved text to copy from.
      setActionError(tx(
        `这个版本已经过期：${err.message}。下面是新版本，你的修改没有保存。`,
        `This version is out of date: ${err.message}. The latest version is shown below; your edits were not saved.`,
      ));
      setLostDraft(drafts.changes);
      setDrafts(null);
    }
    // A stale answer means the page shows an old version: read the new one.
    if (err instanceof V1Error && err.status === 409) setAttempt((n) => n + 1);
    onChanged();
  };
  const act = async (text: string, run: () => Promise<MemoryDetail | { deleted: boolean }>) => {
    setBusy(true);
    setActionError("");
    setNotice("");
    try {
      const done = await run();
      if ("deleted" in done) {
        onChanged();
        onBack();
        return;
      }
      setDetail(done);
      setNotice(text);
      setDrafts(null);
      onChanged();
    } catch (err) {
      failed(err);
    } finally {
      setBusy(false);
      setAsk(null);
    }
  };

  if (error) {
    return (
      <p role="alert" className="flex flex-wrap items-center gap-2 text-sm text-destructive">
        {tx(`读不到 ${id}：${error}`, `Could not load ${id}: ${error}`)}
        <Button type="button" size="sm" variant="outline" onClick={() => { setError(""); setAttempt((n) => n + 1); }}>{tx("重试", "Retry")}</Button>
        <Button type="button" size="sm" variant="ghost" onClick={onBack}>{tx("返回列表", "Back to list")}</Button>
      </p>
    );
  }
  if (!detail) {
    return (
      <p role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
        <Loader2 className="h-4 w-4 animate-spin motion-reduce:animate-none" aria-hidden="true" />
        {tx("加载中…", "Loading…")}
      </p>
    );
  }

  const state = detail.state;
  const current = detail.current;
  const hash = detail.content_hash ?? current?.content_hash ?? null;
  const flags = flagWords(detail, locale, current?.large_removal);
  const off = !canAct || busy;
  const reasonText = detail.reason ? REASON_LABELS[locale][detail.reason] : null;

  const saveDrafts = (confirm: boolean) => {
    if (!drafts) return;
    void act(
      confirm ? tx("已保存并确认，等待写入", "Saved and confirmed, queued to write") : tx("已保存为新版本", "Saved as a new revision"),
      () => memoryEdit(detail.id, drafts.base, drafts.changes, confirm),
    );
  };

  return (
    <article aria-label={detail.id} className="space-y-4 rounded-lg border border-border bg-card p-4 sm:p-5">
      <div className="flex flex-wrap items-center gap-2">
        <Button type="button" variant="ghost" size="sm" onClick={onBack} className="lg:hidden">
          <ArrowLeft className="h-4 w-4" aria-hidden="true" />{tx("返回列表", "Back to list")}
        </Button>
        <h2 className="text-base font-semibold">{detail.id}</h2>
        <Badge variant="outline">{KIND_LABELS[locale][detail.kind] ?? detail.kind}</Badge>
        <Badge variant={state === "blocked" || state === "conflict" ? "destructive" : state === "pending" ? "warning" : "outline"}>
          {STATE_LABELS[locale][state] ?? state}
        </Badge>
        {flags.map((flag) => <Badge key={flag} variant="warning">{flag}</Badge>)}
        {hash && (
          <span className="ml-auto font-mono text-xs text-muted-foreground" title={tx("内容指纹：确认的是这一版", "Content fingerprint: confirmation applies to this revision")}>
            {tx(`指纹 ${shortHash(hash)}`, `hash ${shortHash(hash)}`)}
          </span>
        )}
      </div>

      {(state === "blocked" || state === "conflict") && (
        <p role="alert" className="break-words text-sm text-destructive">
          {state === "blocked" ? tx("写入受阻", "Write blocked") : tx("写入冲突", "Write conflict")}
          {tx("：", ": ")}
          {reasonText ?? detail.reason ?? tx("没有给出原因。", "No reason provided.")}
        </p>
      )}
      {current?.large_removal && (
        <p role="status" className="text-sm text-warning">
          {tx("这版改动删掉了大段已有内容，确认前请看清下面的差异。", "This revision removes a large section of existing content; review the diff below before confirming.")}
        </p>
      )}
      {detail.untrusted && (
        <p role="status" className="text-xs text-muted-foreground">
          {tx("这条的出处是别人发来的消息，没有经过你确认。", "This came from a message sent by someone else and has not been confirmed by you.")}
        </p>
      )}
      {detail.flagged && (
        <p role="status" className="text-xs text-muted-foreground">
          {tx("出处里带有指令的口气：只在你自己同意时才确认。", "The source contains instruction-like wording: confirm only if you agree with it.")}
        </p>
      )}

      <section className="space-y-1">
        <h3 className="text-sm font-semibold">{detail.title || tx("要记的内容", "Memory statement")}</h3>
        <p className="whitespace-pre-wrap break-words text-sm">{detail.statement}</p>
        {detail.why && (
          <p className="whitespace-pre-wrap break-words text-sm text-muted-foreground">
            {tx(`理由：${detail.why}`, `Reason: ${detail.why}`)}
          </p>
        )}
      </section>

      <section className="space-y-2">
        <h3 className="text-sm font-semibold">{tx("写进知识库的改动", "Vault changes")}</h3>
        {!current ? (
          <p role="status" className="text-sm text-muted-foreground">{tx("还没有起草出具体改动。", "No concrete changes have been drafted yet.")}</p>
        ) : drafts ? (
          <EditChanges changes={drafts.changes} onChange={(changes) => setDrafts({ ...drafts, changes })} disabled={off} />
        ) : (
          <Changes revision={current} />
        )}
      </section>

      <section className="space-y-1">
        <h3 className="text-sm font-semibold">
          {tx("出处", "Sources")} <span className="font-normal text-muted-foreground">{detail.sources.length}</span>
        </h3>
        {detail.sources.length === 0 ? (
          <p className="text-sm text-muted-foreground">{tx("没有记录出处。", "No sources recorded.")}</p>
        ) : (
          <ul className="space-y-2">
            {detail.sources.map((source, index) => (
              <li key={index} className="space-y-0.5 text-sm">
                <p className="text-xs text-muted-foreground">
                  {SOURCE_LABELS[locale][source.kind] ?? source.kind}
                  {source.task_id ? <> · <a className="text-primary underline" href={`#tasks/${encodeURIComponent(source.task_id)}`}>{tx(`任务 ${source.task_id}`, `Task ${source.task_id}`)}</a></> : null}
                  {source.lead ? ` · ${source.lead}` : ""}
                  {source.channel ? ` · ${source.channel}` : ""}
                  {source.said_at ? ` · ${relativeTime(source.said_at, locale)}` : ""}
                </p>
                {source.quote && <blockquote className="whitespace-pre-wrap break-words border-l-2 border-border pl-3">{source.quote}</blockquote>}
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="space-y-1">
        <h3 className="text-sm font-semibold">{tx("历史", "History")}</h3>
        <ul className="space-y-0.5 text-xs text-muted-foreground">
          {detail.events.map((event, index) => (
            <li key={index} className="break-words">
              {relativeTime(event.at, locale)} · {EVENT_LABELS[locale][event.action] ?? event.action} ·{" "}
              {event.actor === "user" ? tx("你", "You") : event.actor === "manager" ? tx("管家", "Manager") : tx("系统", "System")}
              {event.note ? `${tx("：", ": ")}${event.note}` : ""}
            </li>
          ))}
        </ul>
      </section>

      {!canAct && (
        <p role="status" className="text-xs text-muted-foreground">
          {tx("记忆写入没有打开：按钮暂时不可用。", "Memory writing is turned off: actions are currently disabled. ")}
          <a className="text-primary underline" href={SETTINGS_LINK}>{tx("去设置", "Open Settings")}</a>
        </p>
      )}
      {actionError && (
        <p role="alert" className="break-words text-sm text-destructive">
          {actionError}
          {actionError.startsWith(DISABLED[locale]) && <> <a className="underline" href={SETTINGS_LINK}>{tx("去设置", "Open Settings")}</a></>}
        </p>
      )}
      {notice && <p role="status" className="text-sm text-success">{notice}</p>}
      {lostDraft && (
        <details className="text-sm">
          <summary className="cursor-pointer">{tx("你没保存的修改", "Your unsaved edits")}</summary>
          <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-words rounded-md border border-border p-2 font-mono text-xs">
            {lostDraft.map((c) => changeText(c, locale)).join("\n\n")}
          </pre>
        </details>
      )}

      <div className="flex flex-wrap gap-2">
        {drafts ? (
          <>
            <Button type="button" disabled={off} onClick={() => saveDrafts(false)}>{tx("保存", "Save")}</Button>
            <Button type="button" disabled={off} onClick={() => saveDrafts(true)}>{tx("保存并写入", "Save & write")}</Button>
            <Button type="button" variant="outline" disabled={busy} onClick={() => setDrafts(null)}>{tx("放弃修改", "Discard edits")}</Button>
          </>
        ) : (
          <>
            {state === "pending" && hash && (
              <Button type="button" disabled={off} onClick={() => void act(tx("已确认，等待写入", "Confirmed, queued to write"), () => memoryConfirm(detail.id, hash))}>
                {tx("确认写入", "Confirm & write")}
              </Button>
            )}
            {state === "pending" && current && (
              <Button type="button" variant="outline" disabled={off} onClick={() => { setLostDraft(null); setDrafts({ base: current.content_hash, changes: current.changes.map((c) => ({ ...c })) }); }}>
                {tx("编辑", "Edit")}
              </Button>
            )}
            {state === "blocked" && (
              <Button type="button" disabled={off} onClick={() => void act(tx("已重试，等待写入", "Retried, queued to write"), () => memoryRetry(detail.id))}>
                {tx("重试", "Retry")}
              </Button>
            )}
            {state === "expired" && (
              <Button type="button" disabled={off} onClick={() => void act(tx("已恢复", "Revived"), () => memoryRevive(detail.id))}>
                {tx("恢复", "Revive")}
              </Button>
            )}
            {["pending", "blocked", "conflict", "expired"].includes(state) && (
              <Button type="button" variant="outline" disabled={off} onClick={() => { setReason(""); setAsk("reject"); }}>
                {tx("驳回", "Reject")}
              </Button>
            )}
            {state !== "writing" && (
              <Button type="button" variant="destructive" disabled={off} onClick={() => setAsk("delete")}>
                {tx("删除", "Delete")}
              </Button>
            )}
          </>
        )}
      </div>

      {ask === "reject" && (
        <ConfirmDialog title={tx(`驳回 ${detail.id}`, `Reject ${detail.id}`)} onClose={() => setAsk(null)}>
          <label htmlFor="memory-reject-reason" className={LABEL}>{tx("原因（可不填）", "Reason (optional)")}</label>
          <Input id="memory-reject-reason" value={reason} onChange={(e) => setReason(e.target.value)} />
          <div className="flex justify-end gap-2">
            <Button type="button" variant="outline" onClick={() => setAsk(null)}>{tx("取消", "Cancel")}</Button>
            <Button type="button" disabled={busy} onClick={() => void act(tx("已驳回", "Rejected"), () => memoryReject(detail.id, reason.trim() || undefined))}>
              {tx("驳回", "Reject")}
            </Button>
          </div>
        </ConfirmDialog>
      )}
      {ask === "delete" && (
        <ConfirmDialog title={tx(`删除 ${detail.id}`, `Delete ${detail.id}`)} onClose={() => setAsk(null)}>
          <p className="text-sm">
            {tx(
              "删除后这条记录和它的历史就没有了，只留下一个防止它再被提议的指纹。已经写进知识库的笔记不会动。",
              "Deleting removes this entry and its history, leaving only a tombstone fingerprint to prevent re-proposal. Notes already written to the vault are untouched.",
            )}
          </p>
          <div className="flex justify-end gap-2">
            <Button type="button" variant="outline" onClick={() => setAsk(null)}>{tx("取消", "Cancel")}</Button>
            <Button type="button" variant="destructive" disabled={busy} onClick={() => void act(tx("已删除", "Deleted"), () => memoryDelete(detail.id))}>
              {tx("删除", "Delete")}
            </Button>
          </div>
        </ConfirmDialog>
      )}
    </article>
  );
}

/** The server's own unified diff per file; without one, the change as written. */
function Changes({ revision }: { revision: NonNullable<MemoryDetail["current"]> }) {
  const { locale, tx } = useLocale();
  const diffs = revision.diffs ?? {};
  const paths = [...new Set(revision.changes.map((change) => change.path))];
  return (
    <div className="space-y-3">
      {revision.diffs_problem && (
        <p role="status" className="break-words text-sm text-warning">
          {tx("看不到和知识库现状的差异：", "Cannot show diff against the current vault: ")}
          {DIFF_PROBLEM_LABELS[locale][revision.diffs_problem] ?? revision.diffs_problem}
        </p>
      )}
      {paths.map((path) => {
        const stats = revision.diff_stats[path];
        const ops = revision.changes.filter((change) => change.path === path).map((change) => OP_LABELS[locale][change.op] ?? change.op);
        return (
          <div key={path} className="space-y-1">
            <p className="break-all text-xs"><span className="font-mono">{path}</span>
              <span className="text-muted-foreground"> · {ops.join(locale === "zh" ? "、" : ", ")}{stats ? ` · +${stats.added ?? 0} −${stats.removed ?? 0}` : ""}</span></p>
            {diffs[path] ? <DiffText text={diffs[path]} /> : (
              <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-words rounded-md border border-border p-2 font-mono text-xs">
                {revision.changes.filter((change) => change.path === path).map((c) => changeText(c, locale)).join("\n")}
              </pre>
            )}
          </div>
        );
      })}
    </div>
  );
}

function changeText(change: MemoryChange, locale: Locale): string {
  switch (change.op) {
    case "create_note": case "replace_note": return change.content;
    case "append_line":
      return locale === "zh"
        ? `${change.under ? `在「${change.under}」下追加：\n` : "追加：\n"}${change.line}`
        : `${change.under ? `Append under "${change.under}":\n` : "Append:\n"}${change.line}`;
    case "replace_line": return `- ${change.old}\n+ ${change.new}`;
  }
}

function DiffText({ text }: { text: string }) {
  const { tx } = useLocale();
  return (
    <pre className="max-h-80 overflow-auto rounded-md border border-border p-2 font-mono text-xs" aria-label={tx("差异", "Diff")}>
      {text.split("\n").map((line, index) => (
        <div key={index} className={cn("whitespace-pre-wrap break-words",
          line.startsWith("+") && !line.startsWith("+++") && "bg-success/10 text-success",
          line.startsWith("-") && !line.startsWith("---") && "bg-destructive/10 text-destructive",
          line.startsWith("@@") && "text-muted-foreground")}>{line || " "}</div>
      ))}
    </pre>
  );
}

/** Editing changes the text only; the operation, path and anchors stay as drafted. */
function EditChanges({ changes, onChange, disabled }: { changes: MemoryChange[]; onChange: (next: MemoryChange[]) => void; disabled: boolean }) {
  const { locale } = useLocale();
  const set = (index: number, change: MemoryChange) => onChange(changes.map((c, i) => (i === index ? change : c)));
  return (
    <div className="space-y-3">
      {changes.map((change, index) => {
        const id = `memory-edit-${index}`;
        return (
          <div key={index} className="space-y-1.5">
            <label htmlFor={id} className={LABEL}>{OP_LABELS[locale][change.op] ?? change.op} · <span className="font-mono">{change.path}</span></label>
            {change.op === "create_note" || change.op === "replace_note" ? (
              <textarea id={id} rows={10} className={TEXTAREA} disabled={disabled} value={change.content}
                        onChange={(e) => set(index, { ...change, content: e.target.value })} />
            ) : change.op === "append_line" ? (
              <textarea id={id} rows={2} className={TEXTAREA} disabled={disabled} value={change.line}
                        onChange={(e) => set(index, { ...change, line: e.target.value })} />
            ) : (
              <textarea id={id} rows={2} className={TEXTAREA} disabled={disabled} value={change.new}
                        onChange={(e) => set(index, { ...change, new: e.target.value })} />
            )}
          </div>
        );
      })}
    </div>
  );
}
