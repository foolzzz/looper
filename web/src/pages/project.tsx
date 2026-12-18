import { useEffect, useState } from "react";
import { AlertCircle, Archive, ArchiveRestore, ArrowRight, ChevronDown, ChevronRight, FileCode2, Folder, Loader2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { SandboxExemptBadge } from "@/components/sandbox-exempt-badge";
import { Button } from "@/components/ui/button";
import { ClampedText } from "@/components/clamped-text";
import { ProjectAgentSettingsSection } from "@/components/project-agent-settings";
import { ProjectKnowledgeSection } from "@/components/project-knowledge";
import { ProjectRoleTemplates } from "@/components/role-editor";
import { ProjectRoleSummary } from "@/components/role-stats";
import { ProjectSchedulesSection } from "@/components/project-schedules";
import { ProjectSkillsSection } from "@/components/project-skills";
import { ProjectSpecialistsPanel } from "@/components/project-specialists-panel";
import { ProjectSettingsForm } from "@/components/project-settings";
import { ProjectWorkspaceEnvCard } from "@/components/project-workspace-env";
import { ProjectWorkspaceGroupCard } from "@/components/project-workspace-group-card";
import { TabStrip } from "@/components/tab-strip";
import { TokenSpendAnalytics } from "@/components/token-spend-analytics";
import { WorkFileExplorer } from "@/components/work-file-explorer";
import {
  fetchKnowledge,
  fetchProjectAgentSettings,
  fetchProjectInstalls,
  fetchTasks,
  READY_STATUS,
  type Project,
  type ProjectAgentSettings,
  type ProjectInstalls,
  type ProjectRole,
  type ProjectKnowledge,
  type TaskInfo,
} from "@/lib/api";
import { useLocale, useWorkLocale, type Locale } from "@/lib/i18n";
import { ADVISOR_LIMITS, ROOM_LIMITS, type AdvisorLimitField, type RoomLimitField } from "@/lib/room";
import { AGENT_PROFILE } from "@/lib/settings-pages";
import { useProjects } from "@/lib/use-projects";
import { profileName } from "@/lib/use-registry";
import { formatUsd } from "@/lib/usage";
import { cn, formatBytes } from "@/lib/utils";
import { callV1, V1Error } from "@/lib/v1";

/** Task statuses that support one-click archiving (including stopped). */
export const ARCHIVABLE_TASK_STATUSES = new Set(["stopped", "draft", "init", "failed", "cancelled", "completed"]);

async function archiveProjectTask(taskId: string): Promise<void> {
  try {
    await callV1("/api/v1/tasks/archive", { task_id: taskId });
  } catch (err) {
    if (err instanceof V1Error && err.status === 404) {
      await callV1("/api/v1/tasks/done", { task_id: taskId });
      return;
    }
    throw err;
  }
}

async function unarchiveProjectTask(taskId: string): Promise<void> {
  await callV1("/api/v1/tasks/unarchive", { task_id: taskId });
}

async function fetchArchivedProjectTasks(signal?: AbortSignal): Promise<TaskInfo[]> {
  try {
    const result = await callV1<TaskInfo[] | { tasks?: TaskInfo[]; items?: TaskInfo[] }>(
      "/api/v1/tasks/archived_list",
      {},
      { signal },
    );
    if (Array.isArray(result)) return result;
    if (result && typeof result === "object") {
      if ("tasks" in result && Array.isArray(result.tasks)) return result.tasks;
      if ("items" in result && Array.isArray(result.items)) return result.items;
    }
    return [];
  } catch {
    return [];
  }
}

const TABS = [
  { id: "overview", label: "Overview", zhLabel: "概览" },
  { id: "usage", label: "Usage & Spend", zhLabel: "Token 与花费" },
  { id: "knowledge", label: "Knowledge", zhLabel: "知识库" },
  { id: "skills", label: "Skills", zhLabel: "技能" },
  { id: "specialists", label: "Specialists", zhLabel: "常驻专岗" },
  { id: AGENT_PROFILE.slug, label: AGENT_PROFILE.plural, zhLabel: "智能体配置" },
  { id: "roles", label: "Roles", zhLabel: "角色模板" },
  { id: "schedules", label: "Schedules", zhLabel: "定时调度" },
  { id: "settings", label: "Settings", zhLabel: "项目设置" },
] as const;
type Tab = (typeof TABS)[number]["id"];

const ROOM_LIMIT_ZH: Record<RoomLimitField, string> = {
  room_post_per_minute: "每分钟发帖上限",
  room_broadcasts_per_run: "单次运行广播上限",
  room_message_max_chars: "单条消息长度（字符）",
  room_messages_per_task: "单任务消息上限",
  room_ping_pong_rounds: "往返轮次上限",
  room_wait_max_seconds: "收件箱等待（秒）",
  room_consult_budget_usd: "单次咨询预算（美元）",
  room_consult_timeout_seconds: "咨询超时（秒）",
  room_consults_per_task: "单任务咨询次数",
};

const ADVISOR_LIMIT_ZH: Record<AdvisorLimitField, string> = {
  advisor_consult_budget_usd: "单次咨询预算（美元）",
  advisor_budget_usd: "单任务预算（美元）",
  advisor_consults_per_task: "单任务咨询次数",
  advisor_consults_per_step: "单步咨询次数",
};

function taskStatusLabel(status: string, locale: Locale): string {
  if (locale === "zh") {
    switch (status) {
      case READY_STATUS:
        return "就绪";
      case "running":
        return "运行中";
      case "executing":
        return "执行中";
      case "assigned":
        return "已分配";
      case "pending":
        return "排队中";
      case "stopped":
        return "已停止";
      case "waiting_user":
        return "等你回复";
      case "awaiting_budget":
        return "等你决定花费";
      case "waiting":
        return "等待中";
      case "completed":
        return "已完成";
      case "failed":
        return "失败";
      case "cancelled":
        return "已取消";
      default:
        return status;
    }
  }
  return status === READY_STATUS
    ? "ready"
    : status === "awaiting_budget"
      ? "等你决定花费"
      : status === "waiting_user"
        ? "Waiting for you"
        : status === "waiting"
          ? "Waiting"
          : status;
}

/** How many tasks, documents and skills the overview lists before pointing to the full list. */
const PREVIEW = 5;

const tasksHref = (projectId: string) => `#tasks?project=${encodeURIComponent(projectId)}`;
const errorText = (err: unknown) => (err instanceof Error ? err.message : String(err));

/** Load `load()` once per key; the answer, or the error when it failed. */
function useLoad<T>(load: () => Promise<T>, key: string) {
  const [state, setState] = useState<{ key: string; data?: T; error?: string } | null>(null);
  useEffect(() => {
    let alive = true;
    load()
      .then((data) => alive && setState({ key, data }))
      .catch((err) => alive && setState({ key, error: errorText(err) }));
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  return state?.key === key ? state : null;
}

function OverviewCard({
  title,
  meta,
  action,
  children,
}: {
  title: string;
  meta?: React.ReactNode;
  action?: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <section aria-label={title} className="flex flex-col rounded-lg border border-border bg-card px-5 py-4">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <h2 className="text-sm font-semibold">{title}</h2>
        {meta && <span className="text-xs tabular-nums text-muted-foreground">{meta}</span>}
      </div>
      <div className="mt-3 flex-1 space-y-2">{children}</div>
      {action && <div className="mt-3 border-t border-border pt-3">{action}</div>}
    </section>
  );
}

function CardLink({ href, onClick, children }: { href?: string; onClick?: () => void; children: React.ReactNode }) {
  const className =
    "inline-flex items-center gap-1 rounded-sm text-xs font-medium text-primary underline-offset-2 hover:underline pointer-coarse:min-h-11 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
  return href ? (
    <a href={href} className={className}>
      {children}
      <ArrowRight className="h-3 w-3" aria-hidden="true" />
    </a>
  ) : (
    <button type="button" onClick={onClick} className={className}>
      {children}
      <ArrowRight className="h-3 w-3" aria-hidden="true" />
    </button>
  );
}

function Loading({ error }: { error?: string }) {
  const { tx } = useLocale();
  return error ? (
    <p role="alert" className="text-xs text-destructive">{error}</p>
  ) : (
    <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" aria-label={tx("加载中", "Loading")} />
  );
}

const STATUS_VARIANT: Record<string, "default" | "success" | "warning" | "destructive" | "outline"> = {
  running: "default",
  executing: "default",
  assigned: "default",
  pending: "warning",
  stopped: "warning",
  waiting_user: "warning",
  awaiting_budget: "warning",
  waiting: "outline",
  completed: "success",
  failed: "destructive",
};

function TasksCard({ project }: { project: Project }) {
  const { locale, tx, isZh } = useLocale();
  const loaded = useLoad(
    () => fetchTasks({ projectId: project.project_id, limit: PREVIEW, excludeScheduled: true }),
    `${project.project_id}:${project.task_count}`,
  );
  const [archivedIds, setArchivedIds] = useState<Set<string>>(() => new Set());
  const [localArchived, setLocalArchived] = useState<Record<string, TaskInfo>>({});
  const [showArchived, setShowArchived] = useState(false);
  const [remoteArchived, setRemoteArchived] = useState<TaskInfo[]>([]);
  const [loadingArchived, setLoadingArchived] = useState(false);
  const [busyTaskId, setBusyTaskId] = useState<string | null>(null);
  const [actionError, setActionError] = useState("");

  useEffect(() => {
    if (!showArchived) return;
    const controller = new AbortController();
    setLoadingArchived(true);
    fetchArchivedProjectTasks(controller.signal)
      .then((list) => {
        if (!controller.signal.aborted) {
          setRemoteArchived(list.filter((t) => !t.project_id || t.project_id === project.project_id));
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoadingArchived(false);
      });
    return () => controller.abort();
  }, [showArchived, project.project_id]);

  const handleArchive = async (task: TaskInfo) => {
    setBusyTaskId(task.task_id);
    setActionError("");
    try {
      await archiveProjectTask(task.task_id);
      setArchivedIds((prev) => {
        const next = new Set(prev);
        next.add(task.task_id);
        return next;
      });
      setLocalArchived((prev) => ({ ...prev, [task.task_id]: task }));
    } catch (err) {
      setActionError(errorText(err));
    } finally {
      setBusyTaskId(null);
    }
  };

  const handleRestore = async (task: TaskInfo) => {
    setBusyTaskId(task.task_id);
    setActionError("");
    try {
      await unarchiveProjectTask(task.task_id);
      setArchivedIds((prev) => {
        const next = new Set(prev);
        next.delete(task.task_id);
        return next;
      });
      setLocalArchived((prev) => {
        const next = { ...prev };
        delete next[task.task_id];
        return next;
      });
      setRemoteArchived((prev) => prev.filter((t) => t.task_id !== task.task_id));
    } catch (err) {
      setActionError(errorText(err));
    } finally {
      setBusyTaskId(null);
    }
  };

  const tasks = loaded?.data ? loaded.data.tasks.filter((t) => !archivedIds.has(t.task_id)) : null;
  const archivedMap = new Map<string, TaskInfo>();
  for (const item of remoteArchived) archivedMap.set(item.task_id, item);
  for (const item of Object.values(localArchived)) archivedMap.set(item.task_id, item);
  const archivedTasks = [...archivedMap.values()];

  return (
    <OverviewCard
      title={tx("任务", "Tasks")}
      meta={
        <span className="inline-flex items-center gap-2">
          <span>
            {isZh
              ? `共 ${project.task_count} 个任务${project.active_count ? `，${project.active_count} 个进行中` : ""}`
              : `${project.task_count} ${project.task_count === 1 ? "task" : "tasks"}${project.active_count ? `, ${project.active_count} active` : ""}`}
          </span>
          <button
            type="button"
            aria-pressed={showArchived}
            onClick={() => setShowArchived((prev) => !prev)}
            className={cn(
              "inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-medium transition-colors",
              showArchived
                ? "bg-primary text-primary-foreground"
                : "bg-muted text-muted-foreground hover:text-foreground",
            )}
          >
            <Archive className="h-3 w-3" aria-hidden="true" />
            {tx("已归档", "Archived")}
            {archivedTasks.length > 0 && <span className="opacity-75">{archivedTasks.length}</span>}
          </button>
        </span>
      }
      action={<CardLink href={tasksHref(project.project_id)}>{tx("查看本项目全部任务", "All tasks in this project")}</CardLink>}
    >
      {actionError && <p role="alert" className="text-xs text-destructive">{actionError}</p>}
      {showArchived ? (
        loadingArchived && archivedTasks.length === 0 ? (
          <Loading />
        ) : archivedTasks.length === 0 ? (
          <p className="text-xs text-muted-foreground">{tx("暂无已归档任务", "No archived tasks")}</p>
        ) : (
          <ul className="space-y-1.5">
            {archivedTasks.map((task) => (
              <li key={task.task_id} className="flex items-center gap-2">
                <a
                  href={`#tasks/${encodeURIComponent(task.task_id)}`}
                  className="flex min-w-0 flex-1 items-center gap-2 rounded-sm text-sm hover:underline pointer-coarse:min-h-11 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                >
                  <Badge
                    variant={STATUS_VARIANT[task.status] ?? "outline"}
                    className={isZh || ["waiting_user", "awaiting_budget"].includes(task.status) ? "shrink-0" : "shrink-0 capitalize"}
                  >
                    {taskStatusLabel(task.status, locale)}
                  </Badge>
                  <span className="min-w-0 flex-1 truncate">{task.name || task.requirement}</span>
                </a>
                <button
                  type="button"
                  disabled={busyTaskId === task.task_id}
                  onClick={() => void handleRestore(task)}
                  className="inline-flex shrink-0 items-center gap-1 rounded px-1.5 py-0.5 text-xs text-primary hover:bg-primary/10 disabled:opacity-50"
                >
                  {busyTaskId === task.task_id ? (
                    <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />
                  ) : (
                    <ArchiveRestore className="h-3 w-3" aria-hidden="true" />
                  )}
                  {tx("恢复", "Restore")}
                </button>
              </li>
            ))}
          </ul>
        )
      ) : !tasks ? (
        <Loading error={loaded?.error} />
      ) : tasks.length === 0 ? (
        <p className="text-xs text-muted-foreground">
          {loaded?.data && loaded.data.hidden_scheduled > 0
            ? tx("目前仅有定时调度生成的任务", "Only tasks from schedules so far")
            : tx("暂无任务", "No tasks yet")}
        </p>
      ) : (
        <ul className="space-y-1.5">
          {tasks.map((task) => (
            <li key={task.task_id} className="flex items-center gap-2">
              <a
                href={`#tasks/${encodeURIComponent(task.task_id)}`}
                className="flex min-w-0 flex-1 items-center gap-2 rounded-sm text-sm hover:underline pointer-coarse:min-h-11 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
              >
                {/* A status is one word, shown capitalized; "Waiting for you" is shown as written. */}
                <Badge
                  variant={STATUS_VARIANT[task.status] ?? "outline"}
                  className={isZh || ["waiting_user", "awaiting_budget"].includes(task.status) ? "shrink-0" : "shrink-0 capitalize"}
                >
                  {taskStatusLabel(task.status, locale)}
                </Badge>
                <span className="min-w-0 flex-1 truncate">{task.name || task.requirement}</span>
                {task.cost && task.cost.runs > 0 && (
                  <span className="shrink-0 font-mono text-xs text-muted-foreground">{formatUsd(task.cost.cost_usd)}</span>
                )}
              </a>
              {ARCHIVABLE_TASK_STATUSES.has(task.status) && (
                <button
                  type="button"
                  disabled={busyTaskId === task.task_id}
                  onClick={() => void handleArchive(task)}
                  title={tx("归档任务", "Archive task")}
                  className="inline-flex shrink-0 items-center gap-1 rounded px-1.5 py-0.5 text-xs text-muted-foreground hover:bg-muted hover:text-foreground disabled:opacity-50"
                >
                  {busyTaskId === task.task_id ? (
                    <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />
                  ) : (
                    <Archive className="h-3 w-3" aria-hidden="true" />
                  )}
                  {tx("归档", "Archive")}
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
    </OverviewCard>
  );
}

function KnowledgeCard({ project, onOpen }: { project: Project; onOpen: () => void }) {
  const { tx, isZh } = useLocale();
  const loaded = useLoad<ProjectKnowledge>(() => fetchKnowledge(project.project_id), project.project_id);
  const knowledge = loaded?.data;
  const missing = knowledge?.documents.filter((doc) => doc.missing).length ?? 0;
  return (
    <OverviewCard
      title={tx("知识库", "Knowledge")}
      meta={
        knowledge && (
          isZh
            ? `${knowledge.count} 篇文档 · 已存储 ${formatBytes(knowledge.stored_bytes)}`
            : `${knowledge.count} ${knowledge.count === 1 ? "document" : "documents"} · ${formatBytes(knowledge.stored_bytes)} stored`
        )
      }
      action={<CardLink onClick={onOpen}>{tx("管理知识库", "Manage knowledge")}</CardLink>}
    >
      {!knowledge ? (
        <Loading error={loaded?.error} />
      ) : knowledge.count === 0 ? (
        <p className="text-xs text-muted-foreground">
          {tx("暂无文档。智能体将不会加载知识索引。", "No documents. Agents get no knowledge index.")}
        </p>
      ) : (
        <>
          {missing > 0 && (
            <p className="flex items-center gap-1 text-xs text-warning">
              <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
              {isZh
                ? `有 ${missing} 个引用文件缺失`
                : `${missing} referenced ${missing === 1 ? "file is" : "files are"} missing`}
            </p>
          )}
          <ul className="space-y-1.5">
            {knowledge.documents.slice(0, PREVIEW).map((doc) => (
              <li key={doc.document_id} className="text-xs">
                <span className="font-medium text-foreground">{doc.title}</span>
                <span className="text-muted-foreground"> — {doc.summary}</span>
              </li>
            ))}
          </ul>
          {knowledge.count > PREVIEW && (
            <p className="text-xs text-muted-foreground">
              {isZh ? `还有 ${knowledge.count - PREVIEW} 篇` : `and ${knowledge.count - PREVIEW} more`}
            </p>
          )}
        </>
      )}
    </OverviewCard>
  );
}

function SkillsCard({ project, onOpen }: { project: Project; onOpen: () => void }) {
  const { tx, isZh } = useLocale();
  const loaded = useLoad<ProjectInstalls>(() => fetchProjectInstalls(project.project_id), project.project_id);
  const installs = loaded?.data?.installs;
  return (
    <OverviewCard
      title={tx("技能", "Skills")}
      meta={installs && (isZh ? `已安装 ${installs.length} 项` : `${installs.length} installed`)}
      action={<CardLink onClick={onOpen}>{tx("管理技能", "Manage skills")}</CardLink>}
    >
      {!installs ? (
        <Loading error={loaded?.error} />
      ) : installs.length === 0 ? (
        <p className="text-xs text-muted-foreground">
          {tx("尚未安装技能。可在「技能」标签页安装插件与技能。", "Nothing installed. Install plugins and skills from the Skills tab.")}
        </p>
      ) : (
        <>
          <ul className="space-y-1.5">
            {installs.slice(0, PREVIEW).map((entry) => (
              <li
                key={entry.install_id}
                className={cn("flex flex-wrap items-center gap-x-2 text-xs", !entry.enabled && "opacity-60")}
              >
                <span className="break-all font-mono font-medium text-foreground">{entry.item.qualified_name}</span>
                {!entry.enabled && <span className="text-muted-foreground">{tx("（已关闭）", "(off)")}</span>}
                {entry.inherited && (
                  <Badge variant="outline" className="py-0 text-xs">
                    {tx("全局", "global")}
                  </Badge>
                )}
              </li>
            ))}
          </ul>
          {installs.length > PREVIEW && (
            <p className="text-xs text-muted-foreground">
              {isZh ? `还有 ${installs.length - PREVIEW} 项` : `and ${installs.length - PREVIEW} more`}
            </p>
          )}
        </>
      )}
    </OverviewCard>
  );
}

/** The execution settings a project sets, in words; unset ones inherit and are left out. */
function executionRows(project: Project, locale: Locale): [string, string][] {
  const isZh = locale === "zh";
  const rows: [string, string][] = [];
  if (project.review_policy)
    rows.push([
      isZh ? "评审策略" : "Review",
      project.review_policy === "all"
        ? isZh ? "每一步都交由评审者评审" : "Every step goes to the Reviewer"
        : isZh ? "由规划者决定" : "The Planner decides",
    ]);
  if (project.task_budget_usd != null) rows.push([isZh ? "单任务花费上限" : "Spend cap per task", formatUsd(project.task_budget_usd)]);
  if (project.task_budget_action)
    rows.push([
      isZh ? "达到花费上限时" : "At the task cap",
      project.task_budget_action === "ask"
        ? isZh ? "先问你继续还是停（花费守卫生效）" : "先问你继续还是停（花费守卫 enforce）"
        : project.task_budget_action === "wrap_up"
          ? isZh ? "规划者收尾后标记任务失败" : "The Planner wraps up, then the task fails"
          : isZh ? "立即终止并标记失败" : "The task fails at once",
    ]);
  if (project.supervise_interval_seconds != null)
    rows.push([
      isZh ? "规划者巡检" : "Planner supervision",
      project.supervise_interval_seconds === 0
        ? isZh ? "关闭" : "Off"
        : isZh ? `每 ${project.supervise_interval_seconds} 秒` : `Every ${project.supervise_interval_seconds} s`,
    ]);
  if (project.step_workspaces === "worktree")
    rows.push([
      isZh ? "并行步骤工作区" : "Steps at the same time",
      isZh ? "每步使用独立 git worktree，验收后合并回分支" : "A git worktree each, merged into the branch when accepted",
    ]);
  if (project.task_workspaces === "worktree")
    rows.push([
      isZh ? "执行模式" : "Where tasks run",
      isZh ? "在目录的独立 git worktree 中运行" : "In a git worktree of the directory",
    ]);
  if (project.workspace_links?.length)
    rows.push([isZh ? "链接到 worktree 的路径" : "Linked into Looper's worktrees", project.workspace_links.join(", ")]);
  if (project.verification_paths?.length)
    rows.push([isZh ? "额外验收文件" : "Extra files for verification", project.verification_paths.join(", ")]);
  if (project.operator_notes === "off")
    rows.push([isZh ? "操作者笔记" : "Operator's notes", isZh ? "不提供给智能体" : "Not given to the agents"]);
  if (project.max_step_retries != null)
    rows.push([isZh ? "单步最大重试次数" : "Retries per step", String(project.max_step_retries)]);
  if (project.planner_roles === "on") rows.push([isZh ? "规划者自定义角色" : "Planner roles", isZh ? "已开启" : "On"]);
  if (project.dependency_conditions === "on") rows.push([isZh ? "依赖条件" : "Dependency conditions", isZh ? "已开启" : "On"]);
  if (project.wait_commands === "on") rows.push([isZh ? "等待命令" : "Wait commands", isZh ? "已开启" : "On"]);
  if (project.role_text_max_chars != null)
    rows.push([
      isZh ? "角色文本上限" : "Role text limit",
      isZh
        ? `${project.role_text_max_chars.toLocaleString()} 字符`
        : `${project.role_text_max_chars.toLocaleString()} characters`,
    ]);
  if (project.user_gates === "off") rows.push([isZh ? "人工审批门禁" : "User gates", isZh ? "已关闭" : "Off"]);
  if (project.user_gates !== "off" && project.gate_reminder_hours != null)
    rows.push([
      isZh ? "门禁提醒" : "Gate reminders",
      project.gate_reminder_hours === 0
        ? isZh ? "无" : "None"
        : isZh ? `每 ${project.gate_reminder_hours} 小时` : `Every ${project.gate_reminder_hours} h`,
    ]);
  if (project.agent_room === "off") rows.push([isZh ? "智能体讨论室" : "Agent room", isZh ? "已关闭" : "Off"]);
  if (project.vault === "on") rows.push([isZh ? "知识库同步" : "Knowledge vault", isZh ? "已开启" : "On"]);
  const roomLimits = ROOM_LIMITS.filter(({ field }) => project[field] != null)
    .map(({ field, label }) => `${isZh ? ROOM_LIMIT_ZH[field] : label} ${project[field]!.toLocaleString()}`);
  if (roomLimits.length) rows.push([isZh ? "讨论室限额" : "Agent room limits", roomLimits.join(" · ")]);
  if (project.advisor === "on") {
    const limits = ADVISOR_LIMITS.filter(({ field }) => project[field] != null)
      .map(({ field, label }) => `${isZh ? ADVISOR_LIMIT_ZH[field] : label} ${project[field]!.toLocaleString()}`);
    if (project.advisor_fallback_profile) limits.push(`${isZh ? "回落" : "Fallback"} ${project.advisor_fallback_profile}`);
    if (project.advisor_internal_domains?.length)
      limits.push(`${isZh ? "内部域名" : "Internal domains"} ${project.advisor_internal_domains.join(", ")}`);
    rows.push([
      isZh ? "顾问" : "Advisor",
      limits.length ? `${isZh ? "已开启" : "On"} · ${limits.join(" · ")}` : isZh ? "已开启" : "On",
    ]);
  }
  if (project.distill_lessons !== "off")
    rows.push([
      isZh ? "经验沉淀" : "Lessons",
      project.distill_lessons === "draft"
        ? isZh ? "任务完成后生成草稿，在知识库中审核" : "A draft to review in Knowledge when a task completes"
        : isZh ? "任务完成后自动写入知识库" : "Written into knowledge when a task completes",
    ]);
  return rows;
}

const PROJECT_ROLES = [
  ["planner", "Planner", "规划者"],
  ["worker", "Worker", "执行者"],
  ["reviewer", "Reviewer", "评审者"],
] as const;

/** What the project's agents run with: each role's Agent Profile, its spend cap per run when any has one, and which
 * roles this project gives a harness of their own. */
function agentRows(settings: ProjectAgentSettings, locale: Locale): [string, string][] {
  const isZh = locale === "zh";
  const each = (show: (role: ProjectRole) => string) =>
    PROJECT_ROLES.map(([role, label, zhLabel]) => `${isZh ? zhLabel : label} ${show(role)}`).join(" · ");
  const effective = (role: ProjectRole) => settings.roles[role].effective;
  const rows: [string, string][] = PROJECT_ROLES.map(([role, label, zhLabel]) => [
    isZh ? zhLabel : label,
    profileName(effective(role).profile.value),
  ]);
  if (PROJECT_ROLES.some(([role]) => effective(role).run_budget_usd.value != null))
    rows.push([
      isZh ? "单次运行花费上限" : "Spend cap per run",
      each((role) => {
        const cap = effective(role).run_budget_usd.value;
        return cap == null ? (isZh ? "无" : "none") : formatUsd(cap);
      }),
    ]);
  const harness = PROJECT_ROLES.filter(([role]) =>
    ["project", "role_project"].includes(effective(role).harness_prompt.source),
  ).map(([, label, zhLabel]) => (isZh ? zhLabel : label));
  rows.push([
    isZh ? "执行框架提示词" : "Harness",
    harness.length
      ? isZh ? `本项目已配置：${harness.join("、")}` : `set in this project for ${harness.join(", ")}`
      : isZh ? "跟随 设置 → 角色" : "from Settings → Roles",
  ]);
  return rows;
}

function Rows({ rows }: { rows: [string, string][] }) {
  return (
    <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1.5 text-xs">
      {rows.map(([label, value]) => (
        <div key={label} className="contents">
          <dt className="text-muted-foreground">{label}</dt>
          <dd className="break-words font-medium">{value}</dd>
        </div>
      ))}
    </dl>
  );
}

function AgentProfilesCard({ project, onOpen }: { project: Project; onOpen: () => void }) {
  const { locale, tx } = useLocale();
  const agents = useLoad(() => fetchProjectAgentSettings(project.project_id), project.project_id);
  return (
    <OverviewCard
      title={tx("角色配置", AGENT_PROFILE.plural)}
      action={<CardLink onClick={onOpen}>{tx("前往角色配置修改", `Change in ${AGENT_PROFILE.plural}`)}</CardLink>}
    >
      {agents?.data ? <Rows rows={agentRows(agents.data, locale)} /> : <Loading error={agents?.error} />}
    </OverviewCard>
  );
}

function ExecutionCard({ project, onOpen }: { project: Project; onOpen: () => void }) {
  const { locale, tx } = useLocale();
  const rows = executionRows(project, locale);
  return (
    <OverviewCard
      title={tx("执行模式与配置", "Execution")}
      action={<CardLink onClick={onOpen}>{tx("前往项目设置修改", "Change in Settings")}</CardLink>}
    >
      {rows.length === 0 ? (
        <p className="text-xs text-muted-foreground">
          {tx("未单独配置：本项目任务将使用默认执行设置。", "Nothing set: this project's tasks run with the defaults.")}
        </p>
      ) : (
        <Rows rows={rows} />
      )}
    </OverviewCard>
  );
}

function ProjectWorkspaceFilesCard({ project }: { project: Project }) {
  const { tx } = useWorkLocale();
  const [expanded, setExpanded] = useState(false);

  return (
    <section
      aria-label={tx("工作区文件与轻编辑", "Workspace Files")}
      data-project-workspace-files=""
      className="flex flex-col rounded-lg border border-border bg-card lg:col-span-2"
    >
      <button
        type="button"
        data-project-files-toggle=""
        aria-expanded={expanded}
        onClick={() => setExpanded((prev) => !prev)}
        className="flex w-full items-center justify-between gap-3 px-5 py-3.5 text-left transition-colors hover:bg-accent/30 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
      >
        <div className="flex min-w-0 items-center gap-2">
          {expanded ? (
            <ChevronDown className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden="true" />
          ) : (
            <ChevronRight className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden="true" />
          )}
          <FileCode2 className="h-4 w-4 shrink-0 text-primary" aria-hidden="true" />
          <h2 className="text-sm font-semibold">{tx("工作区文件与轻编辑", "Workspace Files")}</h2>
        </div>
        <span className="truncate font-mono text-xs text-muted-foreground">
          {project.work_dir || tx("未设置工作目录", "No directory set")}
        </span>
      </button>
      {expanded && (
        <div className="h-[28rem] min-h-0 border-t border-border/80">
          <WorkFileExplorer projectId={project.project_id} />
        </div>
      )}
    </section>
  );
}

function Overview({ project, onTab }: { project: Project; onTab: (tab: Tab) => void }) {
  const { tx } = useLocale();
  return (
    // One column below lg that the cards cannot widen: an implicit column grows to their widest unwrapped row.
    <div className="grid grid-cols-[minmax(0,1fr)] gap-4 lg:grid-cols-2">
      <TasksCard project={project} />
      <OverviewCard
        title={tx("项目背景", "Background")}
        action={<CardLink onClick={() => onTab("settings")}>{tx("在项目设置中编辑", "Edit in Settings")}</CardLink>}
      >
        {project.background ? (
          <ClampedText
            key={project.background}
            text={project.background}
            className="font-mono text-xs leading-relaxed text-foreground/80"
          />
        ) : (
          <p className="text-xs text-muted-foreground">
            {tx(
              "暂无项目背景。这里填写本项目所有智能体都应了解的上下文信息。",
              "No background. It is what every agent on this project should know.",
            )}
          </p>
        )}
      </OverviewCard>
      <KnowledgeCard project={project} onOpen={() => onTab("knowledge")} />
      <SkillsCard project={project} onOpen={() => onTab("skills")} />
      <AgentProfilesCard project={project} onOpen={() => onTab(AGENT_PROFILE.slug)} />
      <ExecutionCard project={project} onOpen={() => onTab("settings")} />
      <ProjectWorkspaceFilesCard project={project} />
    </div>
  );
}

interface ProjectPageProps {
  /** "<project id>", "<project id>/<tab>", "<project id>/knowledge/<draft id>" to open one draft, or
   * "<project id>/profiles/<role, project or planner-choices>" or "<project id>/schedules/<schedule id>" to open one
   * row; "<project id>/schedules/<schedule id>/runs/<run id>" opens one run. */
  sub: string;
  onNavigate: (sub: string) => void;
}

/** One project: an overview, its knowledge, its skills, its Agent Profiles, its role templates, its schedules and its
 * settings, each a tab with its own address. */
export function ProjectPage({ sub, onNavigate }: ProjectPageProps) {
  const { tx, isZh } = useLocale();
  const [projectId, tabPart, focus, ...rest] = sub.split("/");
  const tab: Tab = TABS.some((t) => t.id === tabPart) ? (tabPart as Tab) : "overview";
  const { projects, projectsRoot, error, reload } = useProjects();
  const project = projects?.find((p) => p.project_id === projectId) ?? null;
  // A project the list does not hold yet (just created) is reported missing only after a fresh load confirms it.
  const [confirmedMissing, setConfirmedMissing] = useState("");
  const unknown = !!projects && !project;
  useEffect(() => {
    if (!unknown) return;
    let alive = true;
    reload().then(() => alive && setConfirmedMissing(projectId));
    return () => {
      alive = false;
    };
  }, [unknown, projectId, reload]);

  const openTab = (next: Tab) => onNavigate(next === "overview" ? projectId : `${projectId}/${next}`);

  if (!project) {
    return (
      <div className="p-6">
        {unknown && confirmedMissing === projectId ? (
          <div className="flex flex-wrap items-center justify-between gap-4 rounded-lg border border-border bg-card px-5 py-4 text-sm text-muted-foreground">
            <span>
              {isZh ? (
                <>项目 <span className="font-mono">{projectId}</span> 不存在。</>
              ) : (
                <>Project <span className="font-mono">{projectId}</span> does not exist.</>
              )}
            </span>
            <Button type="button" variant="outline" size="sm" onClick={() => (window.location.hash = "tasks")}>
              {tx("查看全部任务", "Show all tasks")}
            </Button>
          </div>
        ) : error && !projects ? (
          <p role="alert" className="text-sm text-destructive">{error}</p>
        ) : (
          <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" aria-label={tx("加载中", "Loading")} />
        )}
      </div>
    );
  }

  return (
    <div className="mx-auto max-w-5xl space-y-5 p-6">
      <header className="space-y-1.5">
        <h1 className="flex items-center gap-2 text-2xl font-bold">
          <Folder className="h-5 w-5 shrink-0 text-muted-foreground" aria-hidden="true" />
          <span className="min-w-0 break-words">{project.name}</span>
          <SandboxExemptBadge project={project} />
        </h1>
        {project.description && (
          <p className="whitespace-pre-wrap text-sm text-muted-foreground">{project.description}</p>
        )}
        <p className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">
          {project.work_dir ? (
            <span className="break-all font-mono text-foreground/80" title={tx("默认工作目录", "Default directory")}>{project.work_dir}</span>
          ) : (
            <span>{tx("未设置默认工作目录", "No default directory")}</span>
          )}
          <span aria-hidden="true">·</span>
          <a href={tasksHref(project.project_id)} className="inline-flex items-center underline-offset-2 hover:text-foreground hover:underline pointer-coarse:min-h-11">
            {isZh
              ? `共 ${project.task_count} 个任务${project.active_count > 0 ? `，${project.active_count} 个进行中` : ""}`
              : `${project.task_count} ${project.task_count === 1 ? "task" : "tasks"}${project.active_count > 0 ? `, ${project.active_count} active` : ""}`}
          </a>
        </p>
      </header>

      <TabStrip label={tx("项目", "Project")} selected={tab} className="gap-1 border-b border-border [--gutter:--spacing(6)]">
        {TABS.map((t) => (
          <button
            key={t.id}
            type="button"
            role="tab"
            id={`project-tab-${t.id}`}
            aria-selected={tab === t.id}
            aria-controls="project-tabpanel"
            tabIndex={tab === t.id ? 0 : -1}
            onClick={() => openTab(t.id)}
            onKeyDown={(e) => {
              if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
              const i = TABS.findIndex((x) => x.id === tab);
              const next = TABS[(i + (e.key === "ArrowRight" ? 1 : TABS.length - 1)) % TABS.length].id;
              openTab(next);
              document.getElementById(`project-tab-${next}`)?.focus();
            }}
            className={cn(
              "-mb-px whitespace-nowrap border-b-2 px-3 py-2 text-sm font-medium transition-colors pointer-coarse:min-h-11 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
              tab === t.id
                ? "border-primary text-foreground"
                : "border-transparent text-muted-foreground hover:text-foreground",
            )}
          >
            {isZh ? t.zhLabel : t.label}
          </button>
        ))}
      </TabStrip>

      <div id="project-tabpanel" role="tabpanel" aria-labelledby={`project-tab-${tab}`}>
        {tab === "overview" && <Overview project={project} onTab={openTab} />}
        {tab === "usage" && (
          <TokenSpendAnalytics
            key={project.project_id}
            fixedProjectId={project.project_id}
            fixedProjectName={project.name}
            defaultPeriod="7d"
          />
        )}
        {tab === "knowledge" && <ProjectKnowledgeSection projectId={project.project_id} openDraftId={focus} />}
        {tab === "skills" && <ProjectSkillsSection projectId={project.project_id} />}
        {tab === "specialists" && <ProjectSpecialistsPanel key={project.project_id} projectId={project.project_id} />}
        {tab === AGENT_PROFILE.slug && (
          <ProjectAgentSettingsSection key={project.project_id} projectId={project.project_id} linked={focus ?? ""} />
        )}
        {tab === "roles" && (
          <div key={project.project_id} className="space-y-4">
            <ProjectRoleTemplates projectId={project.project_id} rolesOn={project.planner_roles === "on"} />
            <ProjectRoleSummary projectId={project.project_id} />
          </div>
        )}
        {tab === "schedules" && (
          <ProjectSchedulesSection
            key={project.project_id}
            project={project}
            linked={[focus, ...rest].filter(Boolean).join("/")}
            onLink={(scheduleId) => onNavigate(`${projectId}/schedules${scheduleId ? `/${scheduleId}` : ""}`)}
          />
        )}
        {tab === "settings" && (
          <div key={project.project_id} className="space-y-4">
            <ProjectSettingsForm
              project={project}
              projectsRoot={projectsRoot}
              onDeleted={() => (window.location.hash = "tasks")}
            />
            <ProjectWorkspaceGroupCard projectId={project.project_id} primaryWorkDir={project.work_dir} />
            <ProjectWorkspaceEnvCard projectId={project.project_id} />
          </div>
        )}
      </div>
    </div>
  );
}
