import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { AlertTriangle, BookOpen, FileText, GitBranch, Link as LinkIcon, ListTodo, Plus, Terminal, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { RemoteLink } from "@/components/remote-link";
import { LegacyViewBanner } from "@/components/legacy-view-banner";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  ledgerAction, ledgerAdd, ledgerGet, ledgerPage, type LedgerAction, type LedgerAdd, type LedgerAmend,
  type LedgerDetail, type LedgerEvent, type LedgerItem, type LedgerKind, type LedgerPageRequest,
  type LedgerPageResult, type LedgerRef, type LedgerSection, type LedgerStatus, type LedgerVia,
} from "@/lib/api-ledger";
import { useLocale, type Locale } from "@/lib/i18n";
import { useLedger } from "@/lib/use-ledger";
import { errorText } from "@/lib/use-action";
import { V1Error } from "@/lib/v1";

const FIELD = "w-full min-w-0 rounded-md border border-input bg-background px-3 py-2 text-sm pointer-coarse:min-h-11 pointer-coarse:text-base focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-50";
const LINK = "rounded-sm text-primary underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring pointer-coarse:inline-flex pointer-coarse:min-h-11 pointer-coarse:items-center";

const KINDS: Record<Locale, Record<LedgerKind, string>> = {
  zh: { pending: "待办", decision: "决定", work_item: "工作项" },
  en: { pending: "Pending", decision: "Decision", work_item: "Work item" },
};
const STATUSES: Record<Locale, Record<LedgerStatus, string>> = {
  zh: { open: "未结", done: "已完成", cancelled: "已撤销", expired: "已过期", superseded: "已被取代" },
  en: { open: "Open", done: "Done", cancelled: "Cancelled", expired: "Expired", superseded: "Superseded" },
};
const VIA: Record<Locale, Record<LedgerVia, string>> = {
  zh: { api: "操作者接口", cli: "命令行", dashboard: "控制台聊天", lark: "飞书", telegram: "Telegram", system: "系统登记" },
  en: { api: "Operator API", cli: "CLI", dashboard: "Dashboard chat", lark: "Lark", telegram: "Telegram", system: "System" },
};
const TITLES: Record<Locale, Record<LedgerSection, string>> = {
  zh: { attention: "要你拍板", work: "进行中", recent_decisions: "最近决定", all: "筛选结果" },
  en: { attention: "Needs your call", work: "In progress", recent_decisions: "Recent decisions", all: "Filtered results" },
};
const ACTIONS: Record<Locale, Record<LedgerEvent["action"], string>> = {
  zh: { add: "新增", note: "备注", amend: "编辑", confirm: "确认", close: "完成", cancel: "撤销", reopen: "重新打开", supersede: "被新决定取代" },
  en: { add: "Added", note: "Note", amend: "Edited", confirm: "Confirmed", close: "Completed", cancel: "Cancelled", reopen: "Reopened", supersede: "Superseded" },
};
const FIELDS: Record<Locale, Record<string, string>> = {
  zh: { title: "标题", detail: "详情", due_at: "到期", owner: "负责人", owner_kind: "负责人类型", owner_ref: "负责人", project_id: "项目" },
  en: { title: "Title", detail: "Detail", due_at: "Due", owner: "Owner", owner_kind: "Owner kind", owner_ref: "Owner", project_id: "Project" },
};
const REF_KINDS: { key: LedgerRef["kind"]; zh: string; en: string }[] = [
  { key: "task", zh: "任务", en: "Task" },
  { key: "gate", zh: "关卡", en: "Gate" },
  { key: "ledger", zh: "账本", en: "Ledger" },
  { key: "intent", zh: "意图", en: "Intent" },
  { key: "pr", zh: "合并请求", en: "PR" },
  { key: "doc", zh: "文档", en: "Doc" },
  { key: "vault", zh: "知识库", en: "Vault" },
  { key: "url", zh: "链接", en: "URL" },
];

const ownerValid = (owner: string) => {
  if (owner === "user") return true;
  const separator = owner.indexOf(":");
  const kind = owner.slice(0, separator), ref = owner.slice(separator + 1);
  return ["manager", "task", "chat"].includes(kind) && Boolean(ref.trim())
    && (kind === "chat" || /^[\w-]+$/.test(ref));
};
const ownerFilterValid = (owner: string) => ["user", "manager", "task", "chat"].includes(owner) || ownerValid(owner);

const statusText = (item: LedgerItem, locale: Locale) => {
  if (item.status === "open") {
    if (item.kind === "decision") {
      return item.assurance === "user"
        ? (locale === "zh" ? "有效" : "Active")
        : (locale === "zh" ? "待本人核实" : "Needs your confirmation");
    }
    if (item.kind === "work_item") return locale === "zh" ? "进行中" : "In progress";
    return locale === "zh" ? "待你确认" : "Needs your decision";
  }
  return item.status ? STATUSES[locale][item.status] : (locale === "zh" ? "来源状态未知" : "Source status unknown");
};
const dateText = (date: string, locale: Locale) => new Date(date).toLocaleString(locale === "zh" ? "zh-CN" : "en-US");

function normalizedQuery(raw: string) {
  const old = new URLSearchParams(raw), query = new URLSearchParams();
  const status = old.get("status"), kind = old.get("kind"), owner = old.get("owner")?.trim(), project = old.get("project")?.trim();
  if (status && (status === "all" || Object.hasOwn(STATUSES.en, status))) query.set("status", status);
  if (kind && Object.hasOwn(KINDS.en, kind)) query.set("kind", kind);
  if (owner && ownerFilterValid(owner)) query.set("owner", owner);
  if (project && project.length <= 200 && /^[\w-]+$/.test(project)) query.set("project", project);
  const item = old.get("item");
  if (item && /^(?:L-)?\d+$/i.test(item)) {
    const number = Number(item.replace(/^L-/i, ""));
    if (Number.isSafeInteger(number) && number > 0) query.set("item", `L-${String(number).padStart(4, "0")}`);
  }
  return query;
}

interface SectionState { items: LedgerItem[] | null; more: number; cursor: string | null; busy: boolean; error: string; forbidden: boolean; retryPage: "first" | "more" | null; }
const unread = (): SectionState => ({ items: null, more: 0, cursor: null, busy: true, error: "", forbidden: false, retryPage: null });

/** The page fetches its own sections; the sidebar's one-item read supplies only a badge. */

export function LedgerPage({ query = "", onQuery }: { query?: string; onQuery: (query: string, replace?: boolean) => void; }) {
  const { locale, tx } = useLocale();
  const ledger = useLedger();
  const params = useMemo(() => normalizedQuery(query), [query]);
  const canonical = params.toString(), itemId = params.get("item");
  const filters = new URLSearchParams(params);
  filters.delete("item");
  const filterKey = filters.toString(), filtered = Boolean(filterKey);
  const sections: LedgerSection[] = filtered ? ["all"] : ["attention", "work", "recent_decisions"];
  const [groups, setGroups] = useState<Partial<Record<LedgerSection, SectionState>>>({});
  const [missing, setMissing] = useState<LedgerPageResult["missing_operator_ids"]>([]);
  const [reload, setReload] = useState(0), [adding, setAdding] = useState(false);
  const generation = useRef(0), lastFilters = useRef<string | null>(null), controller = useRef<AbortController | null>(null);
  const origin = useRef<HTMLElement | null>(null), wasOpen = useRef(false);
  const forbidden = Object.values(groups).some((group) => group?.forbidden) || ledger.error === "无权访问账本";
  useEffect(() => {
    if (query.replace(/^\?/, "") !== canonical) onQuery(canonical, true);
  }, [canonical, query, onQuery]);
  useEffect(() => {
    if (!itemId && wasOpen.current) origin.current?.focus();
    wasOpen.current = Boolean(itemId);
  }, [itemId]);
  const request = useCallback((section: LedgerSection): LedgerPageRequest => {
    const p = new URLSearchParams(filterKey);
    return {
      section, limit: 10, ...(filtered ? { status: (p.get("status") || "open") as LedgerStatus | "all" } : {}),
      ...(p.has("kind") ? { kind: p.get("kind") as LedgerKind } : {}), ...(p.has("owner") ? { owner: p.get("owner")! } : {}),
      ...(p.has("project") ? { project_id: p.get("project")! } : {})
    };
  }, [filterKey, filtered]);
  useEffect(() => {
    const token = ++generation.current;
    controller.current?.abort();
    if (ledger.enabled !== true) {
      setGroups({});
      return;
    }
    const abort = new AbortController();
    controller.current = abort;
    const changed = lastFilters.current !== filterKey;
    lastFilters.current = filterKey;
    const list: LedgerSection[] = filtered ? ["all"] : ["attention", "work", "recent_decisions"];
    setGroups((old) => Object.fromEntries(list.map((section) => [section, changed || !old[section] ? unread() : { ...old[section], busy: true, error: "" }])));
    for (const section of list) {
      void ledgerPage(request(section), abort.signal).then((result) => {
        if (token !== generation.current || abort.signal.aborted) return;
        setMissing(result.missing_operator_ids);
        setGroups((old) => ({ ...old, [section]: { items: result.items, more: result.more, cursor: result.next_cursor, busy: false, error: "", forbidden: false, retryPage: null } }));
      }).catch((err) => {
        if (token !== generation.current || abort.signal.aborted) return;
        setGroups((old) => ({
          ...old, [section]: {
            ...(old[section] || unread()), busy: false, retryPage: "first",
            error: errorText(err), forbidden: err instanceof V1Error && err.status === 403
          }
        }));
      });
    }
    return () => {
      abort.abort();
    };
  }, [ledger.enabled, ledger.revision, filterKey, filtered, reload, request]);
  async function more(section: LedgerSection) {
    const group = groups[section];
    if (!group?.cursor || group.busy || ledger.enabled !== true) return;
    const token = generation.current, signal = controller.current?.signal;
    setGroups((old) => ({ ...old, [section]: { ...group, busy: true, error: "" } }));
    try {
      const result = await ledgerPage({ ...request(section), cursor: group.cursor }, signal);
      if (token !== generation.current || signal?.aborted) return;
      const entries = new Map((group.items || []).map((item) => [item.id, item]));
      result.items.forEach((item) => entries.set(item.id, item));
      setGroups((old) => ({
        ...old, [section]: {
          items: [...entries.values()], more: result.more,
          cursor: result.next_cursor, busy: false, error: "", forbidden: false, retryPage: null
        }
      }));
    } catch (err) {
      if (token === generation.current && !signal?.aborted) setGroups((old) => ({
        ...old, [section]: {
          ...group, busy: false, retryPage: "more",
          error: errorText(err), forbidden: err instanceof V1Error && err.status === 403
        }
      }));
    }
  }
  function updateFilter(key: string, value: string) {
    const next = new URLSearchParams(params);
    value ? next.set(key, value) : next.delete(key);
    next.delete("item");
    onQuery(next.toString());
  }
  function open(item: LedgerItem, target?: HTMLElement) {
    if (target) origin.current = target;
    const next = new URLSearchParams(params);
    next.set("item", item.id);
    onQuery(next.toString());
  }
  function close() {
    const next = new URLSearchParams(params);
    next.delete("item");
    onQuery(next.toString());
  }
  const loaded = sections.every((section) => groups[section]?.items != null);
  const empty = loaded && sections.every((section) => groups[section]?.items?.length === 0 && !groups[section]?.error);
  const addLabel = tx("新增事项", "New item");
  return <div className="relative h-full min-w-0 overflow-y-auto p-4 sm:p-6 [overflow-wrap:anywhere]">
    <div className="mb-4">
      <LegacyViewBanner
        view="ledger"
        targetHref="#work-items"
        titleZh="工作账本已整合至统一 Work Items 视图，旧版账本继续保持只读与编辑兼容。"
        titleEn="Work Ledger entries are now unified in Work Items while this legacy view stays available."
        actionZh="前往查看"
        actionEn="Open Work Items"
      />
    </div>
    <div className="mb-5 flex flex-wrap items-center justify-between gap-3">
      <h1 className="flex items-center gap-2 text-xl font-semibold">
        <BookOpen className="h-5 w-5" aria-hidden="true" />
        {tx("账本", "Ledger")}
      </h1>
      {ledger.enabled === true && !forbidden && <Button onClick={() => {
        origin.current = document.activeElement as HTMLElement;
        setAdding(true);
      }}>
        <Plus className="h-4 w-4" aria-hidden="true" />
        {addLabel}
      </Button>}
    </div>
    {ledger.enabled === null ? <p role={ledger.error ? "alert" : "status"}>
      {ledger.error ? tx(`读取失败：${ledger.error}`, `Failed to load: ${ledger.error}`) : tx("读取中…", "Loading…")}
      {ledger.error && <Button variant="outline" onClick={ledger.refresh}>{tx("重试", "Retry")}</Button>}
    </p>
      : !ledger.enabled ? <p>
        {tx("账本尚未启用。请在", "Ledger is not enabled yet. Enable it in ")}
        <a href="#settings/chat" className={LINK}>{tx("设置 → 对话", "Settings → Chat")}</a>
        {tx("打开账本。", ".")}
      </p>
        : <>
          <div className="mb-4 flex flex-wrap gap-3" role="group" aria-label={tx("账本筛选", "Ledger filters")}>
            <label className="min-w-32 flex-1 text-sm">
              {tx("状态", "Status")}
              <select className={FIELD} aria-label={tx("状态筛选", "Filter by status")} value={params.get("status") || ""} onChange={(e) => updateFilter("status", e.target.value)}>
                <option value="">{tx("默认未结", "Open (default)")}</option>
                <option value="all">{tx("全部状态", "All statuses")}</option>
                {Object.entries(STATUSES[locale]).map(([key, label]) => <option key={key} value={key}>
                  {label}
                </option>)}
              </select>
            </label>
            <label className="min-w-32 flex-1 text-sm">
              {tx("类型", "Kind")}
              <select className={FIELD} aria-label={tx("类型筛选", "Filter by kind")} value={params.get("kind") || ""} onChange={(e) => updateFilter("kind", e.target.value)}>
                <option value="">{tx("全部类型", "All kinds")}</option>
                {Object.entries(KINDS[locale]).map(([key, label]) => <option key={key} value={key}>
                  {label}
                </option>)}
              </select>
            </label>
            <label className="min-w-36 flex-1 text-sm">
              {tx("负责人", "Owner")}
              <Input
                className="pointer-coarse:text-base"
                aria-label={tx("负责人筛选", "Filter by owner")}
                placeholder={tx("本人 (user) / task:编号", "user / task:id")}
                key={params.get("owner") || ""}
                defaultValue={params.get("owner") || ""}
                onBlur={(e) => updateFilter("owner", e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") e.currentTarget.blur();
                }}
              />
            </label>
            <label className="min-w-32 flex-1 text-sm">
              {tx("项目", "Project")}
              <Input
                className="pointer-coarse:text-base"
                aria-label={tx("项目筛选", "Filter by project")}
                placeholder={tx("项目编号", "Project ID")}
                key={params.get("project") || ""}
                defaultValue={params.get("project") || ""}
                onBlur={(e) => updateFilter("project", e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") e.currentTarget.blur();
                }}
              />
            </label>
            {filtered && <Button variant="outline" className="self-end" onClick={() => onQuery(itemId ? `item=${itemId}` : "")}>{tx("清除筛选", "Clear filters")}</Button>}
          </div>
          {missing.length > 0 && <div role="status" className="mb-4 rounded-md border border-warning/40 bg-warning/10 p-3 text-sm">
            <AlertTriangle className="mr-2 inline h-4 w-4" aria-hidden="true" />
            {locale === "zh" ? (
              <>
                以下机器人未填「我的标识」：
                {missing.map((bot) => bot.name).join("、")}
                。这些私聊的决定会记为转述。请在
                <a href="#settings/channels" className={LINK}>设置 → 渠道</a>
                填写。
              </>
            ) : (
              <>
                Missing operator ID for: {missing.map((bot) => bot.name).join(", ")}. Decisions in these direct chats will be recorded as relayed. Configure them in{" "}
                <a href="#settings/channels" className={LINK}>Settings → Channels</a>.
              </>
            )}
          </div>}
          {forbidden ? <p role="alert">{tx("无权访问账本。请使用操作者会话。", "No access to the ledger. Please use an operator session.")}</p> : <>
            {empty && <p className="mb-4 text-sm text-muted-foreground">
              {filtered ? tx("没有符合筛选的事项", "No items match these filters") : tx("没有未结的事项", "No open items")}
            </p>}
            <div className="space-y-5">
              {sections.map((section) => {
                const group = groups[section] || unread();
                return <section key={section} aria-label={TITLES[locale][section]} className="space-y-2">
                  <h2 className="text-base font-semibold">
                    {TITLES[locale][section]}
                  </h2>
                  {group.items?.map((item) => <button
                    data-ledger-row
                    key={item.id}
                    onClick={(e) => open(item, e.currentTarget)}
                    className="block min-h-11 w-full min-w-0 rounded-md border border-border bg-card p-3 text-left transition-colors hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring motion-reduce:transition-none"
                  >
                    <ItemSummary item={item} />
                  </button>)}
                  {group.busy && <div role="status" className="rounded-md border border-border p-4 text-sm text-muted-foreground">{tx("读取中…", "Loading…")}</div>}
                  {group.error && <p role="alert" className="text-sm text-destructive">
                    {tx("读取失败：", "Failed to load: ")}
                    {group.error}
                    {group.items?.length ? tx("已保留已读事项。", " Already loaded items were kept.") : ""}
                    <Button variant="outline" size="sm" onClick={() => group.retryPage === "more" ? void more(section) : setReload((n) => n + 1)}>{tx("重试", "Retry")}</Button>
                  </p>}
                  {group.more > 0 && <Button variant="outline" disabled={group.busy} onClick={() => void more(section)}>
                    {tx(`另有 ${group.more} 项`, `${group.more} more`)}
                  </Button>}
                </section>;
              })}
            </div>
          </>}
        </>}
    {ledger.enabled === true && itemId && !forbidden && <LedgerDrawer key={itemId} itemId={itemId} onClose={close} onChanged={ledger.changed} />}
    {ledger.enabled === true && adding && !forbidden && <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-background/80 p-3"
      onKeyDown={(e) => {
        if (e.key === "Escape") {
          e.stopPropagation();
          setAdding(false);
          origin.current?.focus();
        }
      }}
    >
      <div role="dialog" aria-modal="true" aria-label={addLabel} onKeyDown={trapFocus} className="max-h-full w-full max-w-xl overflow-y-auto rounded-lg border border-border bg-popover p-4">
        <div className="mb-3 flex items-center justify-between">
          <h2 className="font-semibold">{addLabel}</h2>
          <Button variant="ghost" size="icon" aria-label={tx("关闭新增", "Close new item dialog")} onClick={() => {
            setAdding(false);
            origin.current?.focus();
          }}>
            <X className="h-4 w-4" />
          </Button>
        </div>
        <ItemForm
          onCancel={() => {
            setAdding(false);
            origin.current?.focus();
          }}
          onSaved={(item) => {
            setAdding(false);
            ledger.changed();
            open(item);
          }}
        />
      </div>
    </div>}
  </div>;
}

function ItemSummary({ item }: { item: LedgerItem; }) {
  const { locale, tx } = useLocale();
  const source = item.source?.kind;
  const Icon = source === "gate" ? GitBranch : source === "task" ? ListTodo : item.added_via === "cli" ? Terminal : FileText;
  const sourceLabel = source === "gate"
    ? tx("关卡", "Gate")
    : source === "task"
      ? tx("任务", "Task")
      : source === "confirmation"
        ? tx("确认", "Confirmation")
        : item.added_via === "api" && item.assurance !== "user"
          ? tx("接口转述", "API relayed")
          : item.added_via
            ? VIA[locale][item.added_via]
            : tx("手工", "Manual");
  const overdueDays = item.due_at && item.overdue ? Math.max(1, Math.ceil((Date.now() - new Date(item.due_at).getTime()) / 86_400_000)) : 0;
  return <><div className="flex min-w-0 flex-wrap items-start gap-x-3 gap-y-1">
    <span className="font-mono text-xs text-muted-foreground">
      {item.id}
    </span>
    <span className="min-w-0 flex-1 font-medium [overflow-wrap:anywhere]">
      {item.title}
    </span>
    <Badge variant={item.status === "open" ? "default" : "outline"}>
      {statusText(item, locale)}
    </Badge>
  </div><div className="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-xs text-muted-foreground">
      <span className="inline-flex items-center gap-1">
        <Icon className="h-3 w-3" aria-hidden="true" />
        {sourceLabel}
      </span>
      <span>
        {KINDS[locale][item.kind]}
      </span>
      {item.assurance === "relayed" && <span>
        {tx("转述", "Relayed")}
        {item.kind === "decision" ? tx("，待本人核实", ", needs your confirmation") : ""}
      </span>}
      <span>
        {tx("负责人：", "Owner: ")}
        {item.owner === "user" ? tx("你本人", "You") : item.owner}
      </span>
      {item.project_id && <span>
        {tx("项目：", "Project: ")}
        {item.project_id}
      </span>}
      {item.due_at && <span className={overdueDays ? "text-warning" : ""}>
        {overdueDays
          ? tx(`逾期 ${overdueDays} 天`, `Overdue by ${overdueDays} d`)
          : tx(`到期 ${dateText(item.due_at, locale)}`, `Due ${dateText(item.due_at, locale)}`)}
      </span>}
    </div></>;
}

function trapFocus(event: React.KeyboardEvent<HTMLElement>) {
  if (event.key !== "Tab") return;
  const targets = [...event.currentTarget.querySelectorAll<HTMLElement>('button:not(:disabled),a[href],input:not(:disabled),select:not(:disabled),textarea:not(:disabled),[tabindex="0"]')];
  const first = targets[0], last = targets.at(-1);
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault();
    last?.focus();
  }
  else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first?.focus();
  }
}

function LedgerDrawer({ itemId, onClose, onChanged }: { itemId: string; onClose: () => void; onChanged: () => void; }) {
  const { locale, tx } = useLocale();
  const [detail, setDetail] = useState<LedgerDetail | null>(null), [readError, setReadError] = useState("");
  const [mode, setMode] = useState<"edit" | "note" | null>(null), [note, setNote] = useState("");
  const [busy, setBusy] = useState(false), [writeError, setWriteError] = useState(""), [denied, setDenied] = useState(false), [cancel, setCancel] = useState(false);
  const closeRef = useRef<HTMLButtonElement>(null), sequence = useRef(0), alive = useRef(true), submitting = useRef(false);
  const titleId = useId();
  const read = useCallback(async (signal?: AbortSignal) => {
    const token = ++sequence.current;
    try {
      const result = await ledgerGet(itemId, signal);
      if (alive.current && token === sequence.current && !signal?.aborted) {
        setDetail(result);
        setReadError("");
      }
    }
    catch (err) {
      if (alive.current && token === sequence.current && !signal?.aborted) {
        setReadError(err instanceof V1Error && err.status === 404
          ? tx("未找到此事项", "Item not found")
          : err instanceof V1Error && err.status === 403
            ? tx("无权访问账本", "No access to the ledger")
            : tx(`读取失败：${errorText(err)}`, `Failed to load: ${errorText(err)}`));
        if (err instanceof V1Error && err.status === 403) setDenied(true);
      }
    }
  }, [itemId, tx]);
  useEffect(() => {
    alive.current = true;
    const abort = new AbortController();
    void read(abort.signal);
    closeRef.current?.focus();
    return () => {
      alive.current = false;
      ++sequence.current;
      abort.abort();
    };
  }, [read]);
  useEffect(() => {
    const key = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        onClose();
      }
    };
    window.addEventListener("keydown", key, true);
    return () => window.removeEventListener("keydown", key, true);
  }, [onClose]);
  async function action(args: LedgerAction) {
    if (submitting.current || denied) return;
    submitting.current = true;
    setBusy(true);
    setWriteError("");
    try {
      await ledgerAction(args);
      await read();
      onChanged();
      if (alive.current) {
        setMode(null);
        setNote("");
        setCancel(false);
      }
    }
    catch (err) {
      if (!alive.current) return;
      setWriteError(writeFailure(err, locale));
      if (err instanceof V1Error && err.status === 403) setDenied(true);
      if (err instanceof V1Error && err.status === 409) await read();
    }
    finally {
      submitting.current = false;
      if (alive.current) setBusy(false);
    }
  }
  const item = detail?.item;
  return <div className="fixed inset-0 z-40 flex justify-end bg-background/60">
    <aside
      role="dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      onKeyDown={trapFocus}
      className="h-dvh w-full min-w-0 max-w-xl overflow-y-auto border-l border-border bg-popover p-4 sm:p-6 [overflow-wrap:anywhere]"
    >
      <div className="mb-4 flex items-center justify-between gap-2">
        <h2 id={titleId} className="text-lg font-semibold">
          {tx(`${itemId}详情`, `${itemId} details`)}
        </h2>
        <Button ref={closeRef} variant="ghost" size="icon" aria-label={tx("关闭详情", "Close details")} onClick={onClose}>
          <X className="h-4 w-4" aria-hidden="true" />
        </Button>
      </div>
      {!detail && !readError && <p role="status">{tx("读取中…", "Loading…")}</p>}
      {readError && <p role="alert">
        {readError}
        <Button variant="outline" onClick={() => void read()}>{tx("重试", "Retry")}</Button>
      </p>}
      {item && !denied && <div className="space-y-5">
        <ItemSummary item={item} />
        {item.detail && <p className="whitespace-pre-wrap text-sm">
          {item.detail}
        </p>}
        {item.source && (item.source.href?.startsWith("#tasks/") || item.source.href === "#work" || item.source.href?.startsWith("#work/") || item.source.href?.startsWith("#chat?")
          ? <a className={LINK} href={item.source.href}>{tx("去处理", "Open source")}</a>
          : <p className="text-sm text-muted-foreground">{tx("请回原提问会话处理；来源未提供跳转。", "Handle this in the original conversation; the source did not provide a link.")}</p>)}
        {item.refs.length > 0 && <ul className="space-y-2 text-sm">
          {item.refs.map((ref, n) => <li key={n}>
            <LinkIcon className="mr-1 inline h-3 w-3" aria-hidden="true" />
            {safeRef(ref) ? <RemoteLink href={safeRef(ref)!} className={LINK}>
              {ref.label || ref.ref}
            </RemoteLink> : <span>
              {ref.label ? `${ref.label} · ` : ""}
              {ref.ref}
            </span>}
          </li>)}
        </ul>}
        <div className="flex flex-wrap gap-2" aria-label={tx("事项操作", "Item actions")}>
          {!item.source && item.status === "open" && item.kind === "decision" && item.assurance === "relayed" && <Button disabled={busy || mode !== null} onClick={() => void action({ item: item.id, action: "confirm" })}>{tx("确认", "Confirm")}</Button>}
          {!item.source && item.status === "open" && item.kind !== "decision" && <Button disabled={busy || mode !== null} onClick={() => void action({ item: item.id, action: "close" })}>{tx("完成", "Complete")}</Button>}
          {!item.source && item.status === "open" && <Button variant="outline" disabled={busy || mode !== null} onClick={() => setCancel(true)}>{tx("撤销", "Cancel")}</Button>}
          {!item.source && item.status !== "open" && <Button variant="outline" disabled={busy || mode !== null} onClick={() => void action({ item: item.id, action: "reopen" })}>{tx("重新打开", "Reopen")}</Button>}
          <Button variant="outline" disabled={busy} onClick={() => {
            setMode("edit");
            setWriteError("");
          }}>
            {item.source ? tx("编辑到期、负责人", "Edit due date & owner") : tx("编辑", "Edit")}
          </Button>
          <Button variant="outline" disabled={busy} onClick={() => {
            setMode("note");
            setWriteError("");
          }}>{tx("备注", "Add note")}</Button>
        </div>
        {cancel && <div className="space-y-2 rounded-md border border-warning/40 p-3">
          <p className="text-sm">{tx("确定撤销此事项？历史记录会保留。", "Cancel this item? Its history will be preserved.")}</p>
          <div className="flex flex-wrap gap-2">
            <Button variant="destructive" disabled={busy || mode !== null} onClick={() => void action({ item: item.id, action: "cancel" })}>{tx("确认撤销", "Confirm cancellation")}</Button>
            <Button variant="outline" disabled={busy} onClick={() => setCancel(false)}>{tx("保留事项", "Keep item")}</Button>
          </div>
        </div>}
        {writeError && <p role="alert" className="text-sm text-destructive">
          {writeError}
        </p>}
        {mode === "edit" && <ItemForm
          item={item}
          onCancel={() => setMode(null)}
          onConflict={() => read()}
          onSaved={() => {
            setMode(null);
            void read();
            onChanged();
          }}
        />}
        {mode === "note" && <form
          onSubmit={(e) => {
            e.preventDefault();
            if (note.trim()) void action({ item: item.id, action: "note", note: note.trim() });
          }}
          className="space-y-2"
        >
          <label className="block text-sm">
            {tx("备注", "Note")}
            <textarea autoFocus aria-label={tx("备注内容", "Note content")} className={FIELD} value={note} maxLength={2000} required onChange={(e) => setNote(e.target.value)} />
          </label>
          <div className="flex flex-wrap gap-2">
            <Button type="submit" disabled={busy || !note.trim()}>{tx("保存备注", "Save note")}</Button>
            <Button type="button" variant="outline" disabled={busy} onClick={() => setMode(null)}>{tx("取消编辑", "Cancel edit")}</Button>
          </div>
        </form>}
        <section aria-label={tx("事件时间线", "Event timeline")} className="space-y-3">
          <h3 className="font-semibold">{tx("事件时间线", "Event timeline")}</h3>
          <ol className="space-y-4">
            {detail.events.map((event) => <EventRow key={event.id} event={event} />)}
          </ol>
          <p className="text-xs text-muted-foreground">
            {tx(
              "来源未提供原话会话跳转；有源事项可通过「去处理」定位。",
              'Source quotes do not link back to the original chat; sourced items can be opened via "Open source".',
            )}
          </p>
        </section>
      </div>}
      {denied && <p role="alert">{tx("无权访问账本，已停用提交。", "No access to the ledger; submissions are disabled.")}</p>}
    </aside>
  </div>;
}

function safeRef(ref: LedgerRef): string | null {
  if (ref.kind === "vault") return null;
  try {
    const url = new URL(ref.ref);
    return url.protocol === "http:" || url.protocol === "https:" ? ref.ref : null;
  } catch {
    return null;
  }
}

function displayChange(value: unknown, locale: Locale) {
  if (value == null || value === "") return locale === "zh" ? "已清除" : "Cleared";
  if (typeof value === "string" || typeof value === "number") return String(value);
  return locale === "zh" ? "已更新" : "Updated";
}

function EventRow({ event }: { event: LedgerEvent; }) {
  const { locale, tx } = useLocale();
  const who = event.actor_kind === "user" ? tx("你本人", "You") : event.actor_kind === "relayed" ? tx("转述", "Relayed") : tx("系统", "System");
  return <li className="border-l border-border pl-3 text-sm">
    <p>
      <time className="text-xs text-muted-foreground" dateTime={event.created_at}>
        {dateText(event.created_at, locale)}
      </time>
      {" · "}
      {ACTIONS[locale][event.action]}
    </p>
    <p className="text-muted-foreground">
      {who}
      {event.actor_id ? ` · ${event.actor_id}` : ""}
      {event.relayed_by ? (locale === "zh" ? ` · 经 ${event.relayed_by} 转述` : ` · relayed by ${event.relayed_by}`) : ""}
      {" · "}
      {event.via === "api" && event.actor_kind !== "user" ? tx("接口转述", "API relayed") : VIA[locale][event.via]}
      {event.session_label ? ` · ${event.session_label}` : ""}
    </p>
    {event.quote && <blockquote className="mt-2 whitespace-pre-wrap border-l-2 border-border pl-2">
      {event.quote}
    </blockquote>}
    {event.note && <p className="mt-2 whitespace-pre-wrap">
      {event.note}
    </p>}
    {event.changes && <ul className="mt-2 space-y-1">
      {Object.entries(event.changes).map(([field, value]) => <li key={field}>
        {FIELDS[locale][field] || field}
        {tx("：", ": ")}
        {Array.isArray(value) && value.length === 2 ? `${displayChange(value[0], locale)} → ${displayChange(value[1], locale)}` : displayChange(value, locale)}
      </li>)}
    </ul>}
  </li>;
}

function writeFailure(error: unknown, locale: Locale) {
  if (error instanceof V1Error) {
    if (error.status === 400) {
      return locale === "zh"
        ? `${error.field ? `${FIELDS.zh[error.field] || error.field}：` : "输入有误："}${error.message}`
        : `${error.field ? `${FIELDS.en[error.field] || error.field}: ` : "Invalid input: "}${error.message}`;
    }
    if (error.status === 403) return locale === "zh" ? "无权访问账本，已停用提交。" : "No access to the ledger; submissions are disabled.";
    if (error.status === 409) {
      return locale === "zh"
        ? `发生冲突：${error.message}。已重新读取当前事项，输入已保留。`
        : `Conflict: ${error.message}. Reloaded the latest item; your inputs were kept.`;
    }
  }
  return locale === "zh"
    ? `未确认成功：${errorText(error)}。请先刷新核实，避免重复登记或备注。`
    : `Could not confirm completion: ${errorText(error)}. Refresh first to verify before retrying.`;
}

/** A successful write closes the form; conflict and transport failures keep every input. */

function ItemForm({ item, onSaved, onCancel, onConflict }: { item?: LedgerItem; onSaved: (item: LedgerItem) => void; onCancel: () => void; onConflict?: () => Promise<void>; }) {
  const { locale, tx } = useLocale();
  const [kind, setKind] = useState<LedgerKind>(item?.kind || "pending"), [title, setTitle] = useState(item?.title || ""), [detail, setDetail] = useState(item?.detail || "");
  const [due, setDue] = useState(item?.due_at || ""), [owner, setOwner] = useState(item?.owner || "user"), [project, setProject] = useState(item?.project_id || ""), [quote, setQuote] = useState("");
  const [refs, setRefs] = useState<LedgerRef[]>([]), [busy, setBusy] = useState(false), [error, setError] = useState(""), [field, setField] = useState<string | null>(null), [denied, setDenied] = useState(false);
  const pending = useRef(false), formRef = useRef<HTMLFormElement>(null), alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);
  useEffect(() => {
    formRef.current?.querySelector<HTMLElement>("input,textarea,select")?.focus();
  }, []);
  const sourced = Boolean(item?.source);
  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (pending.current || denied) return;
    setError("");
    setField(null);
    if ((!sourced && !title.trim()) || !ownerValid(owner || "user")) {
      setError(!title.trim() && !sourced
        ? tx("标题不能为空", "Title cannot be empty")
        : tx("负责人应为 user、manager:编号、task:编号 或 chat:引用", "Owner must be user, manager:<id>, task:<id>, or chat:<ref>"));
      return;
    }
    pending.current = true;
    setBusy(true);
    try {
      let result: LedgerItem;
      if (item) {
        const fields: LedgerAmend = {};
        if (!sourced) {
          if (title.trim() !== item.title) fields.title = title.trim();
          if (detail !== item.detail) fields.detail = detail || null;
          if ((project || null) !== item.project_id) fields.project_id = project || null;
        }
        if ((due || null) !== item.due_at) fields.due = due || null;
        if ((owner || "user") !== item.owner) fields.owner = owner || null;
        if (!Object.keys(fields).length) {
          setError(tx("没有修改，请更新字段后保存。", "No changes made. Update a field before saving."));
          return;
        }
        result = await ledgerAction({ item: item.id, action: "amend", fields });
      } else {
        const body: LedgerAdd = { kind, title: title.trim(), detail, due: due || null, owner: owner || "user", project_id: project || null, quote: quote || null, refs };
        result = await ledgerAdd(body);
      }
      if (alive.current) onSaved(result);
    } catch (err) {
      if (!alive.current) return;
      setError(writeFailure(err, locale));
      if (err instanceof V1Error) {
        setField(err.field || null);
        if (err.status === 403) setDenied(true);
        if (err.status === 409) await onConflict?.();
      }
    } finally {
      pending.current = false;
      if (alive.current) setBusy(false);
    }
  }
  return <form ref={formRef} className="space-y-3" onSubmit={submit}>
    <fieldset disabled={busy || denied} className="min-w-0 space-y-3">
      {!item && <label className="block text-sm">
        {tx("类型", "Kind")}
        <select aria-label={tx("事项类型", "Item kind")} className={FIELD} value={kind} onChange={(e) => setKind(e.target.value as LedgerKind)}>
          {Object.entries(KINDS[locale]).map(([key, label]) => <option key={key} value={key}>
            {label}
          </option>)}
        </select>
      </label>}
      {kind === "decision" && !item && <p className="text-sm text-warning">{tx("保存为本人已确认的决定。", "Will be saved as a decision confirmed by you.")}</p>}
      {!sourced && <><label className="block text-sm">
        {tx("标题", "Title")}
        <Input
          aria-label={tx("标题", "Title")}
          name="title"
          aria-invalid={field?.split(".").at(-1) === "title"}
          className="pointer-coarse:text-base"
          value={title}
          maxLength={200}
          required
          onChange={(e) => setTitle(e.target.value)}
        />
      </label><label className="block text-sm">
          {tx("详情", "Detail")}
          <textarea aria-label={tx("详情", "Detail")} className={FIELD} value={detail} maxLength={4000} rows={3} onChange={(e) => setDetail(e.target.value)} />
        </label></>}
      <label className="block text-sm">
        {tx("到期（日期或 ISO 时间，留空清除）", "Due (date or ISO timestamp; leave blank to clear)")}
        <Input
          aria-label={tx("到期", "Due")}
          name="due"
          aria-invalid={field?.split(".").at(-1) === "due"}
          className="pointer-coarse:text-base"
          value={due}
          maxLength={100}
          placeholder="2026-12-01"
          onChange={(e) => setDue(e.target.value)}
        />
      </label>
      <label className="block text-sm">
        {tx("负责人", "Owner")}
        <Input
          aria-label={tx("负责人", "Owner")}
          name="owner"
          aria-invalid={field?.split(".").at(-1) === "owner"}
          className="pointer-coarse:text-base"
          value={owner}
          placeholder={tx("user / manager:编号 / task:编号 / chat:引用", "user / manager:id / task:id / chat:ref")}
          onChange={(e) => setOwner(e.target.value)}
        />
      </label>
      {!sourced && <label className="block text-sm">
        {tx("项目编号（留空清除）", "Project ID (leave blank to clear)")}
        <Input
          aria-label={tx("项目", "Project")}
          name="project_id"
          aria-invalid={field?.split(".").at(-1) === "project_id"}
          className="pointer-coarse:text-base"
          value={project}
          onChange={(e) => setProject(e.target.value)}
        />
      </label>}
      {!item && <><label className="block text-sm">
        {tx("原话（可选，记录你当前输入）", "Quote (optional, record your original wording)")}
        <textarea aria-label={tx("原话", "Quote")} className={FIELD} value={quote} maxLength={1000} rows={2} onChange={(e) => setQuote(e.target.value)} />
      </label><div className="space-y-2">
          <p className="text-sm">{tx("相关引用", "References")}</p>
          {refs.map((ref, n) => <div key={n} className="grid min-w-0 gap-2 rounded-md border border-border p-2">
            <select
              aria-label={tx(`引用 ${n + 1} 类型`, `Reference ${n + 1} kind`)}
              className={FIELD}
              value={ref.kind}
              onChange={(e) => setRefs((old) => old.map((r, index) => index === n ? { ...r, kind: e.target.value as LedgerRef["kind"] } : r))}
            >
              {REF_KINDS.map((option) => <option key={option.key} value={option.key}>
                {locale === "zh" ? option.zh : option.en}
              </option>)}
            </select>
            <Input
              className="pointer-coarse:text-base"
              aria-label={tx(`引用 ${n + 1}`, `Reference ${n + 1}`)}
              value={ref.ref}
              maxLength={500}
              required
              onChange={(e) => setRefs((old) => old.map((r, index) => index === n ? { ...r, ref: e.target.value } : r))}
            />
            <Input
              className="pointer-coarse:text-base"
              aria-label={tx(`引用 ${n + 1} 标签`, `Reference ${n + 1} label`)}
              value={ref.label || ""}
              maxLength={200}
              onChange={(e) => setRefs((old) => old.map((r, index) => index === n ? { ...r, label: e.target.value } : r))}
            />
            <Button type="button" variant="outline" onClick={() => setRefs((old) => old.filter((_, index) => index !== n))}>
              {tx(`移除引用 ${n + 1}`, `Remove reference ${n + 1}`)}
            </Button>
          </div>)}
          {refs.length < 10 && <Button variant="outline" type="button" onClick={() => setRefs((old) => [...old, { kind: "url", ref: "" }])}>{tx("添加引用", "Add reference")}</Button>}
        </div></>}
    </fieldset>
    {error && <p role="alert" className="text-sm text-destructive">
      {error}
    </p>}
    <div className="flex flex-wrap gap-2">
      <Button type="submit" disabled={busy || denied}>
        {busy ? tx("保存中…", "Saving…") : tx("保存", "Save")}
      </Button>
      <Button type="button" variant="outline" disabled={busy} onClick={onCancel}>{tx("取消编辑", "Cancel edit")}</Button>
    </div>
  </form>;
}
