import { useEffect, useRef, useState } from "react";
import { Loader2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { ConfirmDialog } from "@/components/confirm-dialog";
import { LeadSources } from "@/components/lead-sources";
import { TabStrip } from "@/components/tab-strip";
import { LABEL, SELECT } from "@/components/registry-ui";
import { fetchProjectsList, fetchWorkflows, type Project, type Workflow } from "@/lib/api";
import {
  intentAlertSendersDelete, intentAlertSendersList, intentAlertSendersPut,
  intentBindingsDelete, intentBindingsList, intentBindingsPut,
  intentTypesArchive, intentTypesCreate, intentTypesHistory, intentTypesList, intentTypesRollback,
  intentTypesSave, intentTypesSetProjectTemplate,
  intentGroupReadsDelete, intentGroupReadsList, intentGroupReadsPreview, intentGroupReadsPut,
  intentGroupReadsSettingsPut, leadsChats,
  intentRecognitionsList, intentRecognitionsPreview, intentRecognitionsStart, intentRecognitionsSettingsPut,
  type IntentRecognitions, type IntentRecognitionPreview,
  type FollowedGroups, type FollowedGroupPreview, type LeadChat,
  intentsBuild, intentsList, intentsReject, intentsSettingsGet, intentsStats, intentsUpdate,
  type AlertSender, type Intent, type IntentBinding, type IntentStatsType, type IntentType, type IntentTypeVersion,
} from "@/lib/api-leads";
import { label, rate } from "@/lib/leads-labels";
import { startRealtimeTopic } from "@/lib/polling";
import { useLocale, type Locale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { V1Error } from "@/lib/v1";
import { cn } from "@/lib/utils";

const TABS = [
  { id: "intents", label: { zh: "意图", en: "Intents" } },
  { id: "types", label: { zh: "类型", en: "Types" } },
  { id: "bindings", label: { zh: "会话绑定", en: "Chat bindings" } },
  { id: "alerts", label: { zh: "告警机器人", en: "Alert bots" } },
  { id: "groups", label: { zh: "群需求", en: "Group requests" } },
] as const;
type TabId = (typeof TABS)[number]["id"];
const INTENT_STATES = ["pending", "tasked", "rejected", "expired", "merged"];
const TEXTAREA = "w-full rounded-md border border-input bg-transparent p-3 text-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

const INTENT_STATE_LABELS: Record<Locale, Record<string, string>> = {
  zh: { pending: "待处理", tasked: "已建任务", rejected: "已驳回", expired: "已过期", merged: "已合并", dropped: "已被复核丢弃" },
  en: { pending: "Pending", tasked: "Tasked", rejected: "Rejected", expired: "Expired", merged: "Merged", dropped: "Dropped in review" },
};
const CONFIDENCE_LABELS: Record<Locale, Record<string, string>> = {
  zh: { high: "高", medium: "中", low: "低" },
  en: { high: "High", medium: "Medium", low: "Low" },
};
const PRIORITY_LABELS: Record<Locale, Record<string, string>> = {
  zh: { urgent: "紧急", normal: "普通", quiet: "不推送" },
  en: { urgent: "Urgent", normal: "Normal", quiet: "Quiet" },
};
const PUSH_LABELS: Record<Locale, Record<string, string>> = {
  zh: { none: "未推送", pending: "未推送", sending: "推送中", sent: "已推送", failed: "推送失败", uncertain: "结果不明" },
  en: { none: "Not pushed", pending: "Not pushed", sending: "Pushing", sent: "Pushed", failed: "Push failed", uncertain: "Status unclear" },
};
const EDITED_VIA_LABELS: Record<Locale, Record<string, string>> = {
  zh: { dashboard: "界面", api: "接口", builtin: "内置", cli: "命令行" },
  en: { dashboard: "Dashboard", api: "API", builtin: "Built-in", cli: "CLI" },
};
const RECOGNITION_STATE_LABELS: Record<Locale, Record<"running" | "done" | "failed", string>> = {
  zh: { running: "识别中", done: "已完成", failed: "失败" },
  en: { running: "Running", done: "Done", failed: "Failed" },
};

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

function conflictOf(err: unknown): string {
  return err instanceof V1Error && err.code === "conflict" ? err.message : "";
}

/** The Intents page: pending intents, their types, chat bindings, alert bots and followed groups. */
export function IntentsPage() {
  const { locale, tx } = useLocale();
  const [tab, setTab] = useState<TabId>("intents");
  const [enabled, setEnabled] = useState<boolean | null>(null);
  useEffect(() => {
    let live = true;
    intentsSettingsGet().then(
      (settings) => { if (live) setEnabled(settings.enabled); },
      () => { if (live) setEnabled(null); },
    );
    return () => { live = false; };
  }, []);
  return (
    <div className="mx-auto max-w-5xl space-y-5 p-6 [--gutter:--spacing(6)]">
      <div className="space-y-1">
        <h1 className="text-xl font-semibold">{tx("意图", "Intents")}</h1>
        <p className="text-sm text-muted-foreground">
          {tx("从消息里认出的、还没变成任务的事。", "Actionable items recognized from messages that have not become tasks yet.")}
        </p>
      </div>
      {enabled === false && (
        <p role="status" className="text-sm">
          {tx(
            "意图识别已关闭。建任务和驳回要等它打开；类型和绑定可以先准备。",
            "Intent recognition is turned off. Building tasks and rejecting intents require turning it on; types and bindings can still be prepared.",
          )}
        </p>
      )}
      <TabStrip label={tx("意图", "Intents")} selected={tab} className="gap-1 border-b border-border">
        {TABS.map((item, index) => (
          <button
            key={item.id}
            type="button"
            role="tab"
            id={`intents-tab-${item.id}`}
            aria-selected={tab === item.id}
            aria-controls={`intents-panel-${item.id}`}
            tabIndex={tab === item.id ? 0 : -1}
            onClick={() => setTab(item.id)}
            onKeyDown={(event) => {
              if (event.key !== "ArrowRight" && event.key !== "ArrowLeft") return;
              const next = TABS[(index + (event.key === "ArrowRight" ? 1 : TABS.length - 1)) % TABS.length].id;
              setTab(next);
              document.getElementById(`intents-tab-${next}`)?.focus();
            }}
            className={cn(
              "-mb-px whitespace-nowrap border-b-2 px-3 py-2 text-sm font-medium pointer-coarse:min-h-11 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
              tab === item.id ? "border-primary text-foreground" : "border-transparent text-muted-foreground",
            )}
          >{item.label[locale]}</button>
        ))}
      </TabStrip>
      <div role="tabpanel" id={`intents-panel-${tab}`} aria-labelledby={`intents-tab-${tab}`}>
        {tab === "intents" && <IntentsTab enabled={enabled !== false} />}
        {tab === "types" && <TypesTab />}
        {tab === "bindings" && <BindingsTab />}
        {tab === "alerts" && <AlertsTab />}
        {tab === "groups" && <GroupsTab intentsEnabled={enabled === true} />}
      </div>
    </div>
  );
}

function Notice({ loading, error, conflict, empty, onRetry }: {
  loading: boolean; error: string; conflict: string; empty: string; onRetry: () => void;
}) {
  const { tx } = useLocale();
  if (loading) {
    return (
      <p role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
        <Loader2 className="h-4 w-4 animate-spin motion-reduce:animate-none" aria-hidden="true" />
        {tx("加载中…", "Loading…")}
      </p>
    );
  }
  if (conflict) return <p role="status" data-state="conflict" className="text-sm">{conflict}</p>;
  if (error) {
    return (
      <p role="alert" className="flex flex-wrap items-center gap-2 text-sm text-destructive">
        {error}
        <Button type="button" variant="outline" size="sm" onClick={onRetry}>{tx("重试", "Retry")}</Button>
      </p>
    );
  }
  if (empty) return <p role="status" className="text-sm text-muted-foreground">{empty}</p>;
  return null;
}

function IntentsTab({ enabled }: { enabled: boolean }) {
  const { locale, tx } = useLocale();
  const [states, setStates] = useState<string[]>(["pending"]);
  const [type, setType] = useState("");
  const [project, setProject] = useState("");
  const [chat, setChat] = useState("");
  const [intents, setIntents] = useState<Intent[] | null>(null);
  const [stats, setStats] = useState<IntentStatsType[] | null>(null);
  const [types, setTypes] = useState<IntentType[]>([]);
  const [projects, setProjects] = useState<Project[]>([]);
  const [workflows, setWorkflows] = useState<Workflow[]>([]);
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState("");
  const [loading, setLoading] = useState(true);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let live = true;
    setLoading(true);
    const args = {
      state: states,
      ...(type ? { type } : {}),
      ...(project ? { project_id: project } : {}),
      ...(chat.trim() ? { chat: chat.trim() } : {}),
    };
    Promise.all([intentsList(args), intentsStats(), intentTypesList(), fetchProjectsList(), fetchWorkflows()]).then(
      ([list, statsPage, typePage, projectPage, workflowPage]) => {
        if (!live) return;
        setIntents(list.intents);
        setStats(statsPage.types);
        setTypes(typePage.types);
        setProjects(projectPage.projects);
        setWorkflows(workflowPage);
        setError("");
        setConflict("");
      },
      (err: unknown) => {
        if (!live) return;
        setIntents(null);
        const conflictMessage = conflictOf(err);
        setConflict(conflictMessage);
        setError(conflictMessage ? "" : errorText(err));
      },
    ).finally(() => { if (live) setLoading(false); });
    return () => { live = false; };
  }, [states, type, project, chat, attempt]);

  const replace = (next: Intent) => setIntents((rows) => rows?.map((row) => row.id === next.id ? next : row) ?? rows);
  const onlyPending = states.length === 1 && states[0] === "pending" && !type && !project && !chat.trim();
  return (
    <div className="space-y-4">
      <div className="grid gap-3 sm:grid-cols-2">
        <fieldset className="space-y-1">
          <legend className={LABEL}>{tx("状态", "Status")}</legend>
          <div className="flex flex-wrap gap-x-4 gap-y-1">
            {INTENT_STATES.map((item) => (
              <label key={item} className="flex min-h-11 items-center gap-2 text-sm sm:min-h-0">
                <input type="checkbox" className="h-4 w-4 accent-primary" checked={states.includes(item)} onChange={() => {
                  setStates((current) => current.includes(item) ? current.filter((one) => one !== item) : [...current, item]);
                }} />{label(INTENT_STATE_LABELS[locale], item)}
              </label>
            ))}
          </div>
        </fieldset>
        <div className="grid gap-3 sm:grid-cols-2">
          <label className="space-y-1 text-sm"><span className={LABEL}>{tx("类型", "Type")}</span>
            <select aria-label={tx("类型", "Type")} value={type} onChange={(e) => setType(e.target.value)} className={SELECT}>
              <option value="">{tx("全部类型", "All types")}</option>
              {types.map((item) => <option key={item.key} value={item.key}>{item.name}</option>)}
            </select>
          </label>
          <label className="space-y-1 text-sm"><span className={LABEL}>{tx("项目", "Project")}</span>
            <select aria-label={tx("项目", "Project")} value={project} onChange={(e) => setProject(e.target.value)} className={SELECT}>
              <option value="">{tx("全部项目", "All projects")}</option>
              {projects.map((item) => <option key={item.project_id} value={item.project_id}>{item.name}</option>)}
            </select>
          </label>
          <label className="space-y-1 text-sm sm:col-span-2"><span className={LABEL}>{tx("会话", "Chat")}</span>
            <Input aria-label={tx("会话", "Chat")} value={chat} onChange={(e) => setChat(e.target.value)} placeholder={tx("会话名或 id", "Chat name or ID")} />
          </label>
        </div>
      </div>
      {stats && <StatsStrip stats={stats} />}
      <Notice loading={loading} error={error} conflict={conflict} onRetry={() => setAttempt((n) => n + 1)}
        empty={intents && intents.length === 0
          ? (onlyPending ? tx("待处理的意图没有了", "No pending intents left") : tx("没有符合条件的意图", "No intents match these filters"))
          : ""} />
      <ul className="space-y-3">
        {intents?.map((intent) => (
          <IntentRow key={intent.id} intent={intent} projects={projects} workflows={workflows} enabled={enabled}
            onChange={replace} onError={setError} />
        ))}
      </ul>
    </div>
  );
}

function StatsStrip({ stats }: { stats: IntentStatsType[] }) {
  const { tx } = useLocale();
  if (stats.length === 0) return null;
  return (
    <ul aria-label={tx("统计", "Stats")} className="flex flex-wrap gap-2">
      {stats.map((item) => (
        <li key={item.key} className="min-w-0 rounded-md border border-border px-3 py-2 text-xs">
          <span className="font-medium">{item.name}</span>
          <span className="text-muted-foreground"> {tx("识别", "Recognized")} {item.recognized}</span>
          <span className="text-muted-foreground"> {tx("采纳率", "Adoption")} {rate(item.adoption_rate)}</span>
          <span className="text-muted-foreground"> {tx("驳回率", "Rejection")} {rate(item.rejection_rate)}</span>
        </li>
      ))}
    </ul>
  );
}

function projectChoices(intent: Intent, projects: Project[]): { id: string; name: string }[] {
  const seen = new Set<string>();
  const out: { id: string; name: string }[] = [];
  const add = (id: string, name: string) => { if (id && !seen.has(id)) { seen.add(id); out.push({ id, name }); } };
  for (const candidate of intent.candidates) add(candidate.id, candidate.name);
  if (intent.project) add(intent.project.id, intent.project.name);
  for (const item of projects) add(item.project_id, item.name);
  return out;
}

function IntentRow({
  intent, projects, workflows, enabled, onChange, onError,
}: {
  intent: Intent; projects: Project[]; workflows: Workflow[]; enabled: boolean;
  onChange: (intent: Intent) => void; onError: (message: string) => void;
}) {
  const { locale, tx } = useLocale();
  const [busy, setBusy] = useState(false);
  const [building, setBuilding] = useState(false);
  const [rejecting, setRejecting] = useState(false);
  const [reason, setReason] = useState("");
  const [taskId, setTaskId] = useState(intent.task?.id ?? "");
  const open = intent.state === "pending" || intent.state === "expired";
  const run = async (action: () => Promise<Intent | void>) => {
    setBusy(true);
    onError("");
    try {
      const next = await action();
      if (next) onChange(next);
    } catch (err) {
      onError(conflictOf(err) || errorText(err));
    } finally {
      setBusy(false);
    }
  };
  const projectName = intent.project?.name ?? tx("未选项目", "No project selected");
  const workflowName = intent.effective_workflow?.name ?? intent.workflow?.name ?? tx("项目默认", "Project default");
  return (
    <li className="space-y-2 rounded-lg border border-border p-4">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <span className="font-mono text-xs">{intent.id}</span>
        <Badge>{intent.type.name}</Badge>
        <Badge variant={intent.state === "rejected" ? "destructive" : intent.state === "pending" ? "warning" : "outline"}>
          {label(INTENT_STATE_LABELS[locale], intent.state)}
        </Badge>
        <span>{label(CONFIDENCE_LABELS[locale], intent.confidence)}</span>
        {intent.flagged && <span aria-label="flagged">{tx("⚠️ 需核对", "⚠️ Needs review")}</span>}
        <span className="text-muted-foreground">{label(PUSH_LABELS[locale], intent.push_state)}</span>
        <span className="text-muted-foreground">{tx("到期", "Expires")} {relativeTime(intent.expires_at, locale)}</span>
      </div>
      <p className="text-sm font-medium">{intent.title}</p>
      <p className="whitespace-pre-wrap text-sm text-muted-foreground">{intent.summary}</p>
      <LeadSources sources={intent.sources} total={intent.sources_total} />
      {intent.task && <a className="text-sm text-primary underline-offset-2 hover:underline" href={`#tasks/${intent.task.id}`}>{intent.task.title || intent.task.id}</a>}
      {taskId && !intent.task && <a className="text-sm text-primary underline-offset-2 hover:underline" href={`#tasks/${taskId}`}>{tx(`任务 ${taskId}`, `Task ${taskId}`)}</a>}
      {intent.merged_into && (
        <p className="text-sm">
          {tx("已并入", "Merged into")}{" "}
          <a className="text-primary underline-offset-2 hover:underline" href="#intents">{intent.merged_into}</a>
        </p>
      )}
      {intent.reject_reason && (
        <p className="text-sm text-muted-foreground">{tx(`驳回原因：${intent.reject_reason}`, `Rejection reason: ${intent.reject_reason}`)}</p>
      )}
      {open && (
        <div className="grid gap-3 sm:grid-cols-2">
          <label className="space-y-1 text-sm"><span className={LABEL}>{tx("项目", "Project")}</span>
            <select aria-label={tx(`${intent.id} 项目`, `${intent.id} project`)} value={intent.project?.id ?? ""} disabled={busy} className={SELECT}
              onChange={(e) => void run(async () => (await intentsUpdate({ intent_id: intent.id, project_id: e.target.value || null })).intent)}>
              {!intent.project && <option value="">{tx("选择项目", "Select project")}</option>}
              {projectChoices(intent, projects).map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
            </select>
          </label>
          <label className="space-y-1 text-sm"><span className={LABEL}>{tx("工作流", "Workflow")}</span>
            <select aria-label={tx(`${intent.id} 工作流`, `${intent.id} workflow`)} value={intent.workflow?.key ?? ""} disabled={busy} className={SELECT}
              onChange={(e) => void run(async () => (await intentsUpdate({ intent_id: intent.id, workflow_key: e.target.value || null })).intent)}>
              <option value="">{tx("项目默认", "Project default")}</option>
              {workflows.map((item) => <option key={item.key} value={item.key}>{item.name}</option>)}
            </select>
          </label>
        </div>
      )}
      {open && (
        <div className="flex flex-wrap gap-2">
          <Button type="button" size="sm" disabled={busy || !enabled || !intent.project} onClick={() => setBuilding(true)}>{tx("建任务", "Create task")}</Button>
          <Button type="button" size="sm" variant="outline" disabled={busy || !enabled} onClick={() => { setReason(""); setRejecting(true); }}>{tx("驳回", "Reject")}</Button>
        </div>
      )}
      {building && (
        <ConfirmDialog title={tx(`建任务 ${intent.id}`, `Create task ${intent.id}`)} onClose={() => setBuilding(false)}>
          <p className="text-sm">{tx(`项目：${projectName}`, `Project: ${projectName}`)}</p>
          <p className="text-sm">{tx(`工作流：${workflowName}`, `Workflow: ${workflowName}`)}</p>
          <pre className="whitespace-pre-wrap font-sans text-sm text-muted-foreground">{intent.summary.split("\n").slice(0, 4).join("\n")}</pre>
          <div className="flex justify-end gap-2">
            <Button type="button" variant="outline" onClick={() => setBuilding(false)}>{tx("取消", "Cancel")}</Button>
            <Button type="button" disabled={busy} onClick={() => void run(async () => {
              const built = await intentsBuild({
                intent_id: intent.id,
                ...(intent.project ? { project_id: intent.project.id } : {}),
                ...(intent.workflow ? { workflow_key: intent.workflow.key } : {}),
              });
              setTaskId(built.task_id);
              setBuilding(false);
              return built.intent;
            })}>{tx("建任务", "Create task")}</Button>
          </div>
        </ConfirmDialog>
      )}
      {rejecting && (
        <ConfirmDialog title={tx(`驳回 ${intent.id}`, `Reject ${intent.id}`)} onClose={() => setRejecting(false)}>
          <label htmlFor={`reject-${intent.id}`} className="text-xs text-muted-foreground">{tx("原因（可选）", "Reason (optional)")}</label>
          <textarea id={`reject-${intent.id}`} value={reason} maxLength={200} rows={3} onChange={(e) => setReason(e.target.value)} className={TEXTAREA} />
          <div className="flex justify-end gap-2">
            <Button type="button" variant="outline" onClick={() => setRejecting(false)}>{tx("取消", "Cancel")}</Button>
            <Button type="button" disabled={busy} onClick={() => void run(async () => {
              const rejected = await intentsReject({ intent_id: intent.id, ...(reason.trim() ? { reason: reason.trim() } : {}) });
              setRejecting(false);
              return rejected.intent;
            })}>{tx("驳回", "Reject")}</Button>
          </div>
        </ConfirmDialog>
      )}
    </li>
  );
}

function TypesTab() {
  const { locale, tx } = useLocale();
  const [types, setTypes] = useState<IntentType[] | null>(null);
  const [workflows, setWorkflows] = useState<Workflow[]>([]);
  const [projects, setProjects] = useState<Project[]>([]);
  const [selected, setSelected] = useState("");
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState("");
  const [loading, setLoading] = useState(true);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let live = true;
    setLoading(true);
    Promise.all([intentTypesList(), fetchWorkflows(), fetchProjectsList()]).then(([page, workflowPage, projectPage]) => {
      if (!live) return;
      setTypes(page.types);
      setWorkflows(workflowPage);
      setProjects(projectPage.projects);
      setError("");
      setConflict("");
    }, (err: unknown) => {
      if (!live) return;
      const message = conflictOf(err);
      setConflict(message);
      setError(message ? "" : errorText(err));
    }).finally(() => { if (live) setLoading(false); });
    return () => { live = false; };
  }, [attempt]);
  const current = types?.find((item) => item.key === selected) ?? null;
  return (
    <div className="space-y-4">
      <div className="flex justify-end">
        <Button type="button" size="sm" variant="outline" onClick={() => setCreating((value) => !value)}>{tx("新建类型", "New type")}</Button>
      </div>
      {creating && <TypeCreate workflows={workflows} onCreated={() => { setCreating(false); setAttempt((n) => n + 1); }} onError={setError} />}
      <Notice loading={loading} error={error} conflict={conflict} onRetry={() => setAttempt((n) => n + 1)}
        empty={types && types.length === 0 ? tx("还没有类型", "No intent types yet") : ""} />
      <ul className="space-y-2">
        {types?.map((item) => (
          <li key={item.key}>
            <button type="button" onClick={() => setSelected(item.key)}
              className={cn("flex w-full flex-wrap items-center gap-2 rounded-md border px-3 py-2 text-left text-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                selected === item.key ? "border-primary" : "border-border")}>
              <span className="font-medium">{item.name}</span>
              <span className="font-mono text-xs text-muted-foreground">{item.key}</span>
              {item.builtin && <Badge variant="outline">{tx("内置", "Built-in")}</Badge>}
              <span>{label(PRIORITY_LABELS[locale], item.priority)}</span>
              <span className="text-muted-foreground">{item.default_workflow ?? tx("无默认工作流", "No default workflow")}</span>
              <span>{item.enabled ? tx("已启用", "Enabled") : tx("已关闭", "Disabled")}</span>
              <Badge variant={item.recommended ? "success" : "outline"}>{item.recommended ? tx("推荐", "Recommended") : tx("已修改", "Customized")}</Badge>
            </button>
          </li>
        ))}
      </ul>
      {current && (
        <TypeEditor type={current} workflows={workflows} projects={projects}
          onChange={() => setAttempt((n) => n + 1)} onError={setError} />
      )}
    </div>
  );
}

function TypeCreate({ workflows, onCreated, onError }: { workflows: Workflow[]; onCreated: () => void; onError: (message: string) => void }) {
  const { locale, tx } = useLocale();
  const [key, setKey] = useState("");
  const [name, setName] = useState("");
  const [guidance, setGuidance] = useState("");
  const [priority, setPriority] = useState("normal");
  const [workflow, setWorkflow] = useState("");
  const [busy, setBusy] = useState(false);
  return (
    <form className="grid gap-3 rounded-lg border border-border p-4 sm:grid-cols-2" onSubmit={(event) => {
      event.preventDefault();
      setBusy(true);
      intentTypesCreate({ key: key.trim(), name: name.trim(), guidance: guidance.trim(), priority, ...(workflow ? { default_workflow: workflow } : {}) })
        .then(() => onCreated(), (err: unknown) => onError(conflictOf(err) || errorText(err)))
        .finally(() => setBusy(false));
    }}>
      <label className="space-y-1 text-sm"><span className={LABEL}>{tx("标识", "Key")}</span><Input aria-label={tx("新类型 key", "New type key")} value={key} onChange={(e) => setKey(e.target.value)} /></label>
      <label className="space-y-1 text-sm"><span className={LABEL}>{tx("名称", "Name")}</span><Input aria-label={tx("新类型名称", "New type name")} value={name} onChange={(e) => setName(e.target.value)} maxLength={30} /></label>
      <label className="space-y-1 text-sm sm:col-span-2"><span className={LABEL}>{tx("判断说明", "Guidance")}</span>
        <textarea aria-label={tx("新类型判断说明", "New type guidance")} value={guidance} maxLength={2000} rows={4} onChange={(e) => setGuidance(e.target.value)} className={TEXTAREA} />
      </label>
      <label className="space-y-1 text-sm"><span className={LABEL}>{tx("优先级", "Priority")}</span>
        <select aria-label={tx("新类型优先级", "New type priority")} value={priority} onChange={(e) => setPriority(e.target.value)} className={SELECT}>
          {Object.entries(PRIORITY_LABELS[locale]).map(([value, text]) => <option key={value} value={value}>{text}</option>)}
        </select>
      </label>
      <label className="space-y-1 text-sm"><span className={LABEL}>{tx("默认工作流", "Default workflow")}</span>
        <select aria-label={tx("新类型工作流", "New type workflow")} value={workflow} onChange={(e) => setWorkflow(e.target.value)} className={SELECT}>
          <option value="">{tx("无", "None")}</option>
          {workflows.map((item) => <option key={item.key} value={item.key}>{item.name}</option>)}
        </select>
      </label>
      <div className="sm:col-span-2"><Button type="submit" size="sm" disabled={busy || !key.trim() || !name.trim() || !guidance.trim()}>{tx("创建", "Create")}</Button></div>
    </form>
  );
}

function TypeEditor({
  type, workflows, projects, onChange, onError,
}: {
  type: IntentType; workflows: Workflow[]; projects: Project[]; onChange: () => void; onError: (message: string) => void;
}) {
  const { locale, tx } = useLocale();
  const [name, setName] = useState(type.name);
  const [guidance, setGuidance] = useState(type.guidance);
  const [priority, setPriority] = useState(type.priority);
  const [workflow, setWorkflow] = useState(type.default_workflow ?? "");
  const [versions, setVersions] = useState<IntentTypeVersion[] | null>(null);
  const [rollback, setRollback] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const [historyError, setHistoryError] = useState("");
  useEffect(() => {
    setName(type.name); setGuidance(type.guidance); setPriority(type.priority); setWorkflow(type.default_workflow ?? "");
  }, [type]);
  useEffect(() => {
    let live = true;
    intentTypesHistory({ key: type.key }).then(
      (page) => { if (live) { setVersions(page.versions); setHistoryError(""); } },
      (err: unknown) => { if (live) setHistoryError(conflictOf(err) || errorText(err)); },
    );
    return () => { live = false; };
  }, [type.key, type.version]);
  const save = (action: () => Promise<unknown>) => {
    setBusy(true);
    onError("");
    action().then(onChange, (err: unknown) => onError(conflictOf(err) || errorText(err))).finally(() => setBusy(false));
  };
  return (
    <form className="space-y-4 rounded-lg border border-border p-4" onSubmit={(event) => {
      event.preventDefault();
      save(() => intentTypesSave({ key: type.key, name: name.trim(), guidance: guidance.trim(), priority, default_workflow: workflow || null }));
    }}>
      <div className="grid gap-3 sm:grid-cols-2">
        <label className="space-y-1 text-sm"><span className={LABEL}>{tx("名称", "Name")}</span>
          <Input aria-label={tx("类型名称", "Type name")} value={name} maxLength={30} onChange={(e) => setName(e.target.value)} />
        </label>
        <label className="space-y-1 text-sm"><span className={LABEL}>{tx("优先级", "Priority")}</span>
          <select aria-label={tx("优先级", "Priority")} value={priority} onChange={(e) => setPriority(e.target.value as IntentType["priority"])} className={SELECT}>
            {Object.entries(PRIORITY_LABELS[locale]).map(([value, text]) => <option key={value} value={value}>{text}</option>)}
          </select>
        </label>
      </div>
      <label className="block space-y-1 text-sm">
        <span className="flex items-baseline justify-between gap-2"><span className={LABEL}>{tx("判断说明", "Guidance")}</span>
          <span className={cn("text-[11px] tabular-nums", guidance.length > 2000 ? "text-destructive" : "text-muted-foreground")}>{guidance.length} / 2000</span>
        </span>
        <textarea aria-label={tx("判断说明", "Guidance")} value={guidance} maxLength={2000} rows={5} onChange={(e) => setGuidance(e.target.value)} className={TEXTAREA} />
        <span className="text-xs text-muted-foreground">
          {tx("判断说明是模型看得到的内容；改动会影响识别", "This guidance is shown to the model; changes affect recognition.")}
        </span>
      </label>
      <label className="block space-y-1 text-sm"><span className={LABEL}>{tx("默认工作流", "Default workflow")}</span>
        <select aria-label={tx("默认工作流", "Default workflow")} value={workflow} onChange={(e) => setWorkflow(e.target.value)} className={SELECT}>
          <option value="">{tx("无", "None")}</option>
          {workflows.map((item) => <option key={item.key} value={item.key}>{item.name}</option>)}
        </select>
      </label>
      <div className="flex items-center justify-between gap-3">
        <span className="text-sm">{tx("启用", "Enabled")}</span>
        <Switch checked={type.enabled} disabled={busy} label={tx(`启用 ${type.name}`, `Enable ${type.name}`)} onChange={(next) => save(() => intentTypesSave({ key: type.key, enabled: next }))} />
      </div>
      <ProjectTemplates type={type} projects={projects} workflows={workflows} busy={busy} onSave={(projectId, workflowKey) => {
        save(() => intentTypesSetProjectTemplate({ key: type.key, project_id: projectId, workflow_key: workflowKey }));
      }} />
      <div className="flex flex-wrap justify-end gap-2">
        {!type.builtin && <Button type="button" variant="outline" size="sm" disabled={busy} onClick={() => save(() => intentTypesArchive({ key: type.key }))}>{tx("删除", "Delete")}</Button>}
        <Button type="submit" size="sm" disabled={busy || !name.trim() || !guidance.trim()}>{tx("保存", "Save")}</Button>
      </div>
      <section aria-label={tx("历史", "History")} className="space-y-2 border-t border-border pt-3">
        <h3 className="text-sm font-medium">{tx("历史", "History")}</h3>
        {historyError && <p role="alert" className="text-sm text-destructive">{historyError}</p>}
        {!versions && !historyError && <p role="status" className="text-sm text-muted-foreground">{tx("加载中…", "Loading…")}</p>}
        <ul className="space-y-2">
          {versions?.map((version) => (
            <li key={version.version} className="flex flex-wrap items-center justify-between gap-2 text-sm">
              <span>
                {tx(`第 ${version.version} 版`, `Version ${version.version}`)} · {version.created_at.slice(0, 16).replace("T", " ")} · {label(EDITED_VIA_LABELS[locale], version.edited_via)}
                {version.rolled_back_from != null
                  ? tx(` · 从第 ${version.rolled_back_from} 版回退`, ` · rolled back from v${version.rolled_back_from}`)
                  : ""}
              </span>
              <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => setRollback(version.version)}>
                {tx("回退到这一版", "Roll back to this version")}
              </Button>
            </li>
          ))}
        </ul>
      </section>
      {rollback != null && (
        <ConfirmDialog title={tx(`回退到第 ${rollback} 版`, `Roll back to version ${rollback}`)} onClose={() => setRollback(null)}>
          <p className="text-sm">{tx("回退会写成新的一版，当前内容还在历史里。", "Rolling back creates a new version; the current content remains in history.")}</p>
          <div className="flex justify-end gap-2">
            <Button type="button" variant="outline" onClick={() => setRollback(null)}>{tx("取消", "Cancel")}</Button>
            <Button type="button" disabled={busy} onClick={() => { const version = rollback; setRollback(null); save(() => intentTypesRollback({ key: type.key, version })); }}>
              {tx("回退到这一版", "Roll back to this version")}
            </Button>
          </div>
        </ConfirmDialog>
      )}
    </form>
  );
}

function ProjectTemplates({
  type, projects, workflows, busy, onSave,
}: {
  type: IntentType; projects: Project[]; workflows: Workflow[]; busy: boolean;
  onSave: (projectId: string, workflowKey: string | null) => void;
}) {
  const { tx } = useLocale();
  const [projectId, setProjectId] = useState("");
  const [workflowKey, setWorkflowKey] = useState("");
  const taken = new Set(type.projects.map((item) => item.project_id));
  return (
    <div className="space-y-2">
      <h3 className="text-sm font-medium">{tx("项目模板", "Project templates")}</h3>
      <ul className="space-y-2">
        {type.projects.map((item) => (
          <li key={item.project_id} className="flex flex-wrap items-center gap-2 text-sm">
            <span className="min-w-0 flex-1">{item.project_name}</span>
            <span className="text-muted-foreground">{item.workflow_key ?? tx("无", "None")}</span>
            <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => onSave(item.project_id, null)}>{tx("清除", "Clear")}</Button>
          </li>
        ))}
      </ul>
      <div className="grid gap-2 sm:grid-cols-[1fr_1fr_auto]">
        <select aria-label={tx("模板项目", "Template project")} value={projectId} onChange={(e) => setProjectId(e.target.value)} className={SELECT}>
          <option value="">{tx("选择项目", "Select project")}</option>
          {projects.filter((item) => !taken.has(item.project_id)).map((item) => <option key={item.project_id} value={item.project_id}>{item.name}</option>)}
        </select>
        <select aria-label={tx("模板工作流", "Template workflow")} value={workflowKey} onChange={(e) => setWorkflowKey(e.target.value)} className={SELECT}>
          <option value="">{tx("无", "None")}</option>
          {workflows.map((item) => <option key={item.key} value={item.key}>{item.name}</option>)}
        </select>
        <Button type="button" size="sm" variant="outline" disabled={busy || !projectId} onClick={() => onSave(projectId, workflowKey || null)}>{tx("添加", "Add")}</Button>
      </div>
    </div>
  );
}

function BindingsTab() {
  const { tx } = useLocale();
  const [query, setQuery] = useState("");
  const [bindings, setBindings] = useState<IntentBinding[] | null>(null);
  const [projects, setProjects] = useState<Project[]>([]);
  const [chatId, setChatId] = useState("");
  const [projectId, setProjectId] = useState("");
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState("");
  const [loading, setLoading] = useState(true);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let live = true;
    setLoading(true);
    Promise.all([intentBindingsList(query.trim() ? { query: query.trim() } : {}), fetchProjectsList()]).then(([page, projectPage]) => {
      if (!live) return;
      setBindings(page.bindings);
      setProjects(projectPage.projects);
      setError("");
      setConflict("");
    }, (err: unknown) => {
      if (!live) return;
      const message = conflictOf(err);
      setConflict(message);
      setError(message ? "" : errorText(err));
    }).finally(() => { if (live) setLoading(false); });
    return () => { live = false; };
  }, [query, attempt]);
  const change = (action: () => Promise<{ bindings: IntentBinding[] }>) => {
    action().then((page) => { setBindings(page.bindings); setError(""); }, (err: unknown) => {
      const message = conflictOf(err);
      setConflict(message);
      setError(message ? "" : errorText(err));
    });
  };
  return (
    <div className="space-y-4">
      <Input aria-label={tx("搜索会话", "Search chats")} value={query} onChange={(e) => setQuery(e.target.value)} placeholder={tx("搜索会话", "Search chats")} />
      <form className="grid gap-2 sm:grid-cols-[1fr_1fr_auto]" onSubmit={(event) => {
        event.preventDefault();
        if (!chatId.trim() || !projectId) return;
        change(() => intentBindingsPut({ chat_id: chatId.trim(), project_id: projectId }));
      }}>
        <Input aria-label={tx("会话 id", "Chat ID")} value={chatId} onChange={(e) => setChatId(e.target.value)} placeholder={tx("会话 id", "Chat ID")} />
        <select aria-label={tx("绑定项目", "Bind project")} value={projectId} onChange={(e) => setProjectId(e.target.value)} className={SELECT}>
          <option value="">{tx("选择项目", "Select project")}</option>
          {projects.map((item) => <option key={item.project_id} value={item.project_id}>{item.name}</option>)}
        </select>
        <Button type="submit" size="sm">{tx("添加", "Add")}</Button>
      </form>
      <Notice loading={loading} error={error} conflict={conflict} onRetry={() => setAttempt((n) => n + 1)}
        empty={bindings && bindings.length === 0 ? tx("还没有会话绑定", "No chat bindings yet") : ""} />
      <ul className="space-y-2">
        {bindings?.map((binding) => (
          <li key={binding.chat_id} className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border px-3 py-2 text-sm">
            <span>{binding.chat_name} → {binding.project.name}</span>
            <Button type="button" size="sm" variant="ghost" onClick={() => change(() => intentBindingsDelete({ chat_id: binding.chat_id }))}>{tx("移除", "Remove")}</Button>
          </li>
        ))}
      </ul>
    </div>
  );
}

function AlertsTab() {
  const { locale, tx } = useLocale();
  const [senders, setSenders] = useState<AlertSender[] | null>(null);
  const [candidates, setCandidates] = useState<AlertSender[]>([]);
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState("");
  const [loading, setLoading] = useState(true);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let live = true;
    setLoading(true);
    intentAlertSendersList().then((page) => {
      if (!live) return;
      setSenders(page.senders);
      setCandidates(page.candidates);
      setError("");
      setConflict("");
    }, (err: unknown) => {
      if (!live) return;
      const message = conflictOf(err);
      setConflict(message);
      setError(message ? "" : errorText(err));
    }).finally(() => { if (live) setLoading(false); });
    return () => { live = false; };
  }, [attempt]);
  const change = (action: () => Promise<{ senders: AlertSender[] }>) => {
    action().then(() => setAttempt((n) => n + 1), (err: unknown) => {
      const message = conflictOf(err);
      setConflict(message);
      setError(message ? "" : errorText(err));
    });
  };
  const sep = locale === "zh" ? "、" : ", ";
  return (
    <div className="space-y-4">
      <p className="text-sm text-muted-foreground">{tx("只用于识别「监控异常排查」", 'Used only to recognize "Monitoring alert investigation" intents.')}</p>
      <Notice loading={loading} error={error} conflict={conflict} onRetry={() => setAttempt((n) => n + 1)}
        empty={senders && senders.length === 0 && candidates.length === 0 ? tx("还没有告警机器人", "No alert bots yet") : ""} />
      {senders && senders.length > 0 && (
        <ul className="space-y-2">
          {senders.map((sender) => (
            <li key={sender.app_id} className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border px-3 py-2 text-sm">
              <span className="font-mono text-xs">{sender.app_id}</span>
              <span className="text-muted-foreground">{sender.chats.join(sep) || "—"}</span>
              <span className="tabular-nums">{sender.messages_30d}</span>
              <Button type="button" size="sm" variant="ghost" onClick={() => change(() => intentAlertSendersDelete({ app_id: sender.app_id }))}>{tx("移除", "Remove")}</Button>
            </li>
          ))}
        </ul>
      )}
      {candidates.length > 0 && (
        <ul className="space-y-2">
          {candidates.map((sender) => (
            <li key={sender.app_id} className="flex flex-wrap items-center justify-between gap-2 text-sm">
              <span className="font-mono text-xs">{sender.app_id}</span>
              <span className="text-muted-foreground">{sender.chats.join(sep)} · {sender.messages_30d}</span>
              <Button type="button" size="sm" variant="outline" onClick={() => change(() => intentAlertSendersPut({ app_id: sender.app_id }))}>{tx("加入白名单", "Add to allowlist")}</Button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function GroupsTab({ intentsEnabled }: { intentsEnabled: boolean }) {
  const { locale, tx } = useLocale();
  const dateLocale = locale === "zh" ? "zh-CN" : "en-US";
  const returnFocus = useRef<HTMLElement | null>(null);
  const searchInput = useRef<HTMLInputElement>(null);
  const [page, setPage] = useState<FollowedGroups | null>(null);
  const [query, setQuery] = useState("");
  const [chats, setChats] = useState<LeadChat[]>([]);
  const [pending, setPending] = useState<FollowedGroupPreview["group"] | null>(null);
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState("");
  const [searchError, setSearchError] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [recognitions, setRecognitions] = useState<IntentRecognitions | null>(null);
  const [recognitionError, setRecognitionError] = useState("");
  const [recognition, setRecognition] = useState<{ chat_id: string; name: string; since: string; until: string } | null>(null);
  const [recognitionPreview, setRecognitionPreview] = useState<IntentRecognitionPreview | null>(null);
  const running = recognitions?.recognitions.some((item) => item.state === "running") ?? false;
  useEffect(() => {
    let live = true;
    const load = () => intentRecognitionsList().then((next) => {
      if (live) { setRecognitions(next); setRecognitionError(""); }
    }, (err: unknown) => { if (live) setRecognitionError(errorText(err)); });
    const stop = startRealtimeTopic(["intent.changed"], () => load(), {
      fallbackPollMs: running ? 5000 : 0,
    });
    return () => { live = false; stop(); };
  }, [attempt, running]);
  useEffect(() => {
    let live = true;
    intentGroupReadsList().then((next) => {
      if (!live) return;
      setPage(next);
      setError("");
      setConflict("");
    }, (err: unknown) => {
      if (!live) return;
      const message = conflictOf(err);
      setConflict(message);
      setError(message ? "" : errorText(err));
    }).finally(() => { if (live) setLoading(false); });
    return () => { live = false; };
  }, [attempt]);
  useEffect(() => {
    let live = true;
    leadsChats({ query: query.trim() }).then((next) => {
      if (live) {
        setChats(next.chats.filter((chat) => chat.kind === "group" || chat.kind === "topic"));
        setSearchError("");
      }
    }, (err: unknown) => { if (live) setSearchError(errorText(err)); });
    return () => { live = false; };
  }, [query, attempt]);
  const change = async (action: () => Promise<FollowedGroups>) => {
    setBusy(true);
    try {
      setPage(await action());
      if (pending) searchInput.current?.focus();
      setPending(null);
      setError("");
      setConflict("");
    } catch (err) {
      const message = conflictOf(err);
      setConflict(message);
      setError(message ? "" : errorText(err));
    } finally { setBusy(false); }
  };
  const preview = async (chatId: string) => {
    returnFocus.current = document.activeElement as HTMLElement | null;
    setBusy(true);
    try {
      setPending((await intentGroupReadsPreview({ chat_id: chatId })).group);
      setError("");
      setConflict("");
    } catch (err) {
      const message = conflictOf(err);
      setConflict(message);
      setError(message ? "" : errorText(err));
    } finally { setBusy(false); }
  };
  const closePreview = () => {
    if (busy) return;
    setPending(null);
    returnFocus.current?.focus();
  };
  const handleChooseRecognition = (chat: { chat_id: string; name: string }, until: Date, skipped = false) => {
    returnFocus.current = document.activeElement as HTMLElement | null;
    const since = new Date(until.getTime() - (skipped ? 0 : 7 * 86400000));
    if (skipped) since.setHours(0, 0, 0, 0);
    setRecognition({ ...chat, since: localDateTime(since), until: localDateTime(until) });
    setRecognitionPreview(null);
    setRecognitionError("");
  };
  const closeRecognition = () => {
    if (busy) return;
    setRecognition(null);
    setRecognitionPreview(null);
    returnFocus.current?.focus();
  };
  const recognize = async (start: boolean) => {
    if (!recognition) return;
    setBusy(true);
    try {
      if (start && recognitionPreview) {
        const { recognition: record } = await intentRecognitionsStart({ chat_id: recognition.chat_id,
          since: recognitionPreview.range_from, until: recognitionPreview.range_to });
        setRecognitions((current) => current && { ...current, recognitions: [record, ...current.recognitions] });
        setRecognition(null);
        setRecognitionPreview(null);
        returnFocus.current?.focus();
      } else {
        const since = new Date(recognition.since);
        const until = new Date(recognition.until);
        if (!Number.isFinite(since.getTime()) || !Number.isFinite(until.getTime()) || since >= until
          || until.getTime() > Date.now() || until.getTime() - since.getTime() > 30 * 86400000) {
          throw new Error(tx(
            "请选择不晚于现在、起点早于终点且跨度不超过 30 天的范围",
            "Choose a range no later than now, with start before end and spanning at most 30 days.",
          ));
        }
        setRecognitionPreview(await intentRecognitionsPreview({ chat_id: recognition.chat_id,
          since: since.toISOString(), until: until.toISOString() }));
      }
      setRecognitionError("");
    } catch (err) { setRecognitionError(errorText(err)); }
    finally { setBusy(false); }
  };
  const toggleRecognition = async (enabled: boolean) => {
    setBusy(true);
    try { setRecognitions(await intentRecognitionsSettingsPut({ enabled })); setRecognitionError(""); }
    catch (err) { setRecognitionError(errorText(err)); }
    finally { setBusy(false); }
  };
  const recognitionDisabled = busy || !recognitions?.enabled || !intentsEnabled;
  const followed = new Set(page?.groups.map((group) => group.chat_id));
  return (
    <div className="space-y-4">
      <Notice loading={loading} error={error} conflict={conflict} onRetry={() => { setLoading(true); setAttempt((n) => n + 1); }} empty="" />
      {page && <>
        <div className="flex items-center justify-between gap-3">
          <div className="space-y-1">
            <h2 className="text-sm font-medium">{tx("持续识别群里的开发需求", "Continuously recognize dev requests in groups")}</h2>
            <p className="text-xs text-muted-foreground">
              {tx(
                `只读名单上的群，每次最多 ${page.run_max} 条，每个群每天最多 ${page.day_max} 条；最多关注 ${page.max_groups} 个群。`,
                `Reads only followed groups, up to ${page.run_max} messages per pass and ${page.day_max} per group per day; up to ${page.max_groups} groups.`,
              )}
            </p>
          </div>
          <Switch label={tx("持续识别群需求", "Continuously recognize group requests")} checked={page.enabled} disabled={busy || !page.delivery_enabled}
            onChange={(enabled) => void change(() => intentGroupReadsSettingsPut({ enabled }))} />
        </div>
        {!page.delivery_enabled && (
          <p className="text-sm text-muted-foreground">
            {tx(
              "先在 Settings 打开送达层：名单上的群产生的意图要按非紧急类限量，超出的进晨报",
              "Enable the delivery layer in Settings first: intents from followed groups use non-urgent rate limits, with overflow going to the morning brief.",
            )}
          </p>
        )}
        <div className="flex items-center justify-between gap-3">
          <div className="space-y-1">
            <h2 className="text-sm font-medium">{tx("按请求识别一次", "One-off recognition on demand")}</h2>
            <p className="text-xs text-muted-foreground">
              {tx(
                "先预览，再确认；默认最近 7 天，最多 30 天、2,000 条消息和 $1。结果留在识别记录，不逐条推送。",
                "Preview before confirming; defaults to the last 7 days, capped at 30 days, 2,000 messages, and $1. Results stay in the log and are not pushed one by one.",
              )}
            </p>
          </div>
          <Switch label={tx("启用识别一次", "Enable one-off recognition")} checked={recognitions?.enabled ?? false} disabled={busy || !recognitions}
            onChange={(enabled) => void toggleRecognition(enabled)} />
        </div>
        {recognitionError && !recognition && (
          <p role="alert" className="text-sm text-destructive">
            {recognitionError}
            <Button type="button" size="sm" variant="outline" onClick={() => setAttempt((n) => n + 1)}>{tx("重试", "Retry")}</Button>
          </p>
        )}
        {page.groups.length === 0 && <p role="status" className="text-sm text-muted-foreground">{tx("还没有关注的群", "No followed groups yet")}</p>}
        <ul className="space-y-2" aria-label={tx("关注的群", "Followed groups")}>
          {page.groups.map((group) => <li key={group.chat_id} className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-border px-3 py-2 text-sm">
            <div className="min-w-0 flex-1 space-y-1">
              <div className="flex flex-wrap items-center gap-2"><span className="break-words font-medium">{group.name}</span>
                <Badge variant="outline">{group.kind === "topic" ? tx("话题群", "Topic group") : tx("群", "Group")}</Badge>
                {!group.readable && <Badge variant="outline">{tx("已排除，不读", "Excluded, not read")}</Badge>}
              </div>
              <p className="text-xs text-muted-foreground">
                {tx("加入：", "Added: ")}{new Date(group.added_at).toLocaleString(dateLocale)} · {tx("开始：", "From: ")}{new Date(group.read_from).toLocaleString(dateLocale)}
              </p>
              <p className="text-xs text-muted-foreground tabular-nums">
                {tx(
                  `今天读了 ${group.read_today} 条，跳过 ${group.skipped_today} 条 · 24 小时 ${group.messages_24h} 条消息 · 7 天 ${group.intents_7d} 条意图`,
                  `Read ${group.read_today} today, skipped ${group.skipped_today} · ${group.messages_24h} messages in 24 h · ${group.intents_7d} intents in 7 d`,
                )}
              </p>
            </div>
            <div className="flex gap-2">
              <Button type="button" size="sm" variant="outline" disabled={recognitionDisabled || !group.readable}
                onClick={() => handleChooseRecognition(group, new Date(), group.skipped_today > 0)}>{tx("识别一次", "Recognize once")}</Button>
              <Button type="button" size="sm" variant="ghost" disabled={busy}
              onClick={() => void change(() => intentGroupReadsDelete({ chat_id: group.chat_id }))}>{tx("撤销", "Unfollow")}</Button>
            </div>
          </li>)}
        </ul>
        <div className="space-y-2">
          <Input ref={searchInput} aria-label={tx("搜索群", "Search groups")} value={query} onChange={(event) => { setChats([]); setSearchError(""); setQuery(event.target.value); }} placeholder={tx("搜索要关注的群", "Search groups to follow")} />
          {searchError && <p role="alert" className="text-sm text-destructive">{searchError}</p>}
          <ul className="space-y-2" aria-label={tx("群搜索结果", "Group search results")}>
            {chats.filter((chat) => !followed.has(chat.chat_id)).map((chat) => <li key={chat.chat_id} className="flex flex-wrap items-center justify-between gap-3 text-sm">
              <span className="min-w-0 break-words">{chat.name} · {chat.kind === "topic" ? tx("话题群", "Topic group") : tx("群", "Group")}</span>
              <div className="flex gap-2">
                <Button type="button" size="sm" variant="outline" disabled={recognitionDisabled}
                  onClick={() => handleChooseRecognition(chat, new Date())}>{tx("识别一次", "Recognize once")}</Button>
                <Button type="button" size="sm" variant="outline" disabled={busy || page.groups.length >= page.max_groups}
                onClick={() => void preview(chat.chat_id)}>{tx("关注", "Follow")}</Button>
              </div>
            </li>)}
          </ul>
        </div>
        <section className="space-y-2" aria-label={tx("识别记录", "Recognition history")}>
          <h2 className="text-sm font-medium">{tx("识别记录", "Recognition history")}</h2>
          {recognitions?.recognitions.length === 0 && <p className="text-sm text-muted-foreground">{tx("还没有识别记录", "No recognition runs yet")}</p>}
          {recognitions?.recognitions.map((record) => <article key={record.id} className="space-y-2 rounded-md border border-border p-3 text-sm">
            <div className="flex flex-wrap items-center gap-2"><span className="font-mono">{record.id}</span><span>{record.name}</span>
              <Badge variant="outline">{RECOGNITION_STATE_LABELS[locale][record.state]}</Badge></div>
            <p className="text-xs text-muted-foreground">
              {new Date(record.range_from).toLocaleString(dateLocale)} – {new Date(record.range_to).toLocaleString(dateLocale)} ·{" "}
              {tx(`读了 ${record.events_read} / ${record.events_in_range} 条`, `Read ${record.events_read} / ${record.events_in_range}`)} · ${record.cost_usd.toFixed(4)}
            </p>
            {record.truncated && (
              <p className="text-xs text-muted-foreground">
                {record.truncated === "messages"
                  ? tx("消息超过上限，只识别最新 2,000 条", "Message limit exceeded; only the newest 2,000 messages were processed.")
                  : tx("已到 $1 花费上限，剩余消息未识别", "Reached the $1 cost cap; remaining messages were not processed.")}
              </p>
            )}
            {record.error && <p className="text-sm text-destructive">{record.error}</p>}
            {record.state === "done" && record.intents.length === 0 && (
              <p className="text-sm text-muted-foreground">{tx("没有识别出开发需求", "No dev requests recognized")}</p>
            )}
            <ul className="space-y-1">{record.intents.map((item) => <li key={item.id} className="break-words">
              {item.id} · {item.type.name} · {item.title} · {label(INTENT_STATE_LABELS[locale], item.state)}
            </li>)}</ul>
          </article>)}
        </section>
        {recognition && <ConfirmDialog title={tx(`识别一次：《${recognition.name}》`, `Recognize once: ${recognition.name}`)} onClose={closeRecognition}>
          <p className="text-sm text-muted-foreground">
            {tx("只读范围内已采集的人发消息；不改关注名单和游标。", "Reads only collected human messages in this range; does not change followed groups or cursors.")}
          </p>
          <div className="grid gap-3 sm:grid-cols-2">
            {(["since", "until"] as const).map((field) => {
              const fieldLabel = field === "since" ? tx("范围起点", "Range start") : tx("范围终点", "Range end");
              return (
                <label key={field} className={LABEL}>
                  {fieldLabel}
                  <Input type="datetime-local" aria-label={fieldLabel} value={recognition[field]}
                    disabled={busy}
                    onChange={(event) => { setRecognition({ ...recognition, [field]: event.target.value }); setRecognitionPreview(null); }} />
                </label>
              );
            })}
          </div>
          {recognitionPreview && <div className="space-y-2 text-sm">
            <p>
              {tx(
                `${recognitionPreview.events} 条人发消息，约 $${recognitionPreview.estimate_usd[0]}–$${recognitionPreview.estimate_usd[1]}，上限 $1。`,
                `${recognitionPreview.events} human messages, estimated $${recognitionPreview.estimate_usd[0]}–$${recognitionPreview.estimate_usd[1]}, capped at $1.`,
              )}
            </p>
            {recognitionPreview.truncated === "messages" && (
              <p>
                {tx(
                  `超过 2,000 条，只识别最新 2,000 条；实际起点：${new Date(recognitionPreview.effective_from).toLocaleString(dateLocale)}。`,
                  `Over 2,000 messages; only the latest 2,000 will be processed (effective start: ${new Date(recognitionPreview.effective_from).toLocaleString(dateLocale)}).`,
                )}
              </p>
            )}
            <p>
              {tx(
                "结果作为意图入库，完成后显示在下面的识别记录，不逐条推送。",
                "Results are saved as intents and shown in Recognition history below; they are not pushed individually.",
              )}
            </p>
          </div>}
          {recognitionError && <p role="alert" className="text-sm text-destructive">{recognitionError}</p>}
          <div className="flex justify-end gap-2">
            <Button type="button" size="sm" variant="outline" disabled={busy} onClick={closeRecognition}>{tx("取消", "Cancel")}</Button>
            <Button type="button" size="sm" disabled={busy} onClick={() => void recognize(!!recognitionPreview)}>
              {recognitionPreview ? tx("确认识别", "Confirm recognition") : tx("预览条数和花费", "Preview count & cost")}
            </Button>
          </div>
        </ConfirmDialog>}
        {pending && <ConfirmDialog title={tx("关注这个群", "Follow this group")} onClose={closePreview}>
          <p className="text-sm">
            {tx(
              `从现在起读「${pending.name}」里人发的消息；加入之前的、机器人和导入的都不读。最近 24 小时 ${pending.messages_24h} 条，每天约 $${pending.estimate_usd[0]}–$${pending.estimate_usd[1]}；每个群每天最多 ${page.day_max} 条。推送走送达层，只发你的私聊。`,
              `Starts reading human messages in "${pending.name}" from now on; earlier, bot, and imported messages are skipped. ${pending.messages_24h} messages in the last 24 h (~$${pending.estimate_usd[0]}–$${pending.estimate_usd[1]}/day); capped at ${page.day_max} per group per day. Notifications go through the delivery layer to your direct chat only.`,
            )}
          </p>
          {(error || conflict) && <p role="alert" className="text-sm text-destructive">{error || conflict}</p>}
          <div className="flex justify-end gap-2">
            <Button type="button" size="sm" variant="outline" disabled={busy} onClick={closePreview}>{tx("取消", "Cancel")}</Button>
            <Button type="button" size="sm" disabled={busy} onClick={() => void change(() => intentGroupReadsPut({ chat_id: pending.chat_id }))}>{tx("确认关注", "Confirm follow")}</Button>
          </div>
        </ConfirmDialog>}
      </>}
    </div>
  );
}

function localDateTime(date: Date): string {
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}
