import { useEffect, useState } from "react";
import { AlertCircle, ArrowRight, Folder, Loader2 } from "lucide-react";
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
import { ProjectSettingsForm } from "@/components/project-settings";
import { ProjectWorkspaceEnvCard } from "@/components/project-workspace-env";
import { TabStrip } from "@/components/tab-strip";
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
} from "@/lib/api";
import { ADVISOR_LIMITS, ROOM_LIMITS } from "@/lib/room";
import { AGENT_PROFILE } from "@/lib/settings-pages";
import { useProjects } from "@/lib/use-projects";
import { profileName } from "@/lib/use-registry";
import { formatUsd } from "@/lib/usage";
import { cn, formatBytes } from "@/lib/utils";

const TABS = [
  { id: "overview", label: "Overview" },
  { id: "knowledge", label: "Knowledge" },
  { id: "skills", label: "Skills" },
  { id: AGENT_PROFILE.slug, label: AGENT_PROFILE.plural },
  { id: "roles", label: "Roles" },
  { id: "schedules", label: "Schedules" },
  { id: "settings", label: "Settings" },
] as const;
type Tab = (typeof TABS)[number]["id"];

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
  return error ? (
    <p role="alert" className="text-xs text-destructive">{error}</p>
  ) : (
    <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" aria-label="Loading" />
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
  const loaded = useLoad(
    () => fetchTasks({ projectId: project.project_id, limit: PREVIEW, excludeScheduled: true }),
    `${project.project_id}:${project.task_count}`,
  );
  const tasks = loaded?.data ? loaded.data.tasks : null;
  return (
    <OverviewCard
      title="Tasks"
      meta={`${project.task_count} ${project.task_count === 1 ? "task" : "tasks"}${
        project.active_count ? `, ${project.active_count} active` : ""
      }`}
      action={<CardLink href={tasksHref(project.project_id)}>All tasks in this project</CardLink>}
    >
      {!tasks ? (
        <Loading error={loaded?.error} />
      ) : tasks.length === 0 ? (
        <p className="text-xs text-muted-foreground">
          {loaded?.data && loaded.data.hidden_scheduled > 0 ? "Only tasks from schedules so far" : "No tasks yet"}
        </p>
      ) : (
        <ul className="space-y-1.5">
          {tasks.map((task) => (
            <li key={task.task_id}>
              <a
                href={`#tasks/${encodeURIComponent(task.task_id)}`}
                className="flex items-center gap-2 rounded-sm text-sm hover:underline pointer-coarse:min-h-11 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
              >
                {/* A status is one word, shown capitalized; "Waiting for you" is shown as written. */}
                <Badge
                  variant={STATUS_VARIANT[task.status] ?? "outline"}
                  className={["waiting_user", "awaiting_budget"].includes(task.status) ? "shrink-0" : "shrink-0 capitalize"}
                >
                  {task.status === READY_STATUS ? "ready" : task.status === "awaiting_budget" ? "等你决定花费" : task.status === "waiting_user" ? "Waiting for you" : task.status === "waiting" ? "Waiting" : task.status}
                </Badge>
                <span className="min-w-0 flex-1 truncate">{task.name || task.requirement}</span>
                {task.cost && task.cost.runs > 0 && (
                  <span className="shrink-0 font-mono text-xs text-muted-foreground">{formatUsd(task.cost.cost_usd)}</span>
                )}
              </a>
            </li>
          ))}
        </ul>
      )}
    </OverviewCard>
  );
}

function KnowledgeCard({ project, onOpen }: { project: Project; onOpen: () => void }) {
  const loaded = useLoad<ProjectKnowledge>(() => fetchKnowledge(project.project_id), project.project_id);
  const knowledge = loaded?.data;
  const missing = knowledge?.documents.filter((doc) => doc.missing).length ?? 0;
  return (
    <OverviewCard
      title="Knowledge"
      meta={
        knowledge &&
        `${knowledge.count} ${knowledge.count === 1 ? "document" : "documents"} · ${formatBytes(knowledge.stored_bytes)} stored`
      }
      action={<CardLink onClick={onOpen}>Manage knowledge</CardLink>}
    >
      {!knowledge ? (
        <Loading error={loaded?.error} />
      ) : knowledge.count === 0 ? (
        <p className="text-xs text-muted-foreground">No documents. Agents get no knowledge index.</p>
      ) : (
        <>
          {missing > 0 && (
            <p className="flex items-center gap-1 text-xs text-warning">
              <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
              {missing} referenced {missing === 1 ? "file is" : "files are"} missing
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
            <p className="text-xs text-muted-foreground">and {knowledge.count - PREVIEW} more</p>
          )}
        </>
      )}
    </OverviewCard>
  );
}

function SkillsCard({ project, onOpen }: { project: Project; onOpen: () => void }) {
  const loaded = useLoad<ProjectInstalls>(() => fetchProjectInstalls(project.project_id), project.project_id);
  const installs = loaded?.data?.installs;
  return (
    <OverviewCard
      title="Skills"
      meta={installs && `${installs.length} installed`}
      action={<CardLink onClick={onOpen}>Manage skills</CardLink>}
    >
      {!installs ? (
        <Loading error={loaded?.error} />
      ) : installs.length === 0 ? (
        <p className="text-xs text-muted-foreground">Nothing installed. Install plugins and skills from the Skills tab.</p>
      ) : (
        <>
          <ul className="space-y-1.5">
            {installs.slice(0, PREVIEW).map((entry) => (
              <li
                key={entry.install_id}
                className={cn("flex flex-wrap items-center gap-x-2 text-xs", !entry.enabled && "opacity-60")}
              >
                <span className="break-all font-mono font-medium text-foreground">{entry.item.qualified_name}</span>
                {!entry.enabled && <span className="text-muted-foreground">(off)</span>}
                {entry.inherited && (
                  <Badge variant="outline" className="py-0 text-xs">
                    global
                  </Badge>
                )}
              </li>
            ))}
          </ul>
          {installs.length > PREVIEW && (
            <p className="text-xs text-muted-foreground">and {installs.length - PREVIEW} more</p>
          )}
        </>
      )}
    </OverviewCard>
  );
}

/** The execution settings a project sets, in words; unset ones inherit and are left out. */
function executionRows(project: Project): [string, string][] {
  const rows: [string, string][] = [];
  if (project.review_policy)
    rows.push(["Review", project.review_policy === "all" ? "Every step goes to the Reviewer" : "The Planner decides"]);
  if (project.task_budget_usd != null) rows.push(["Spend cap per task", formatUsd(project.task_budget_usd)]);
  if (project.task_budget_action)
    rows.push([
      "At the task cap",
      project.task_budget_action === "ask" ? "先问你继续还是停（花费守卫 enforce）"
        : project.task_budget_action === "wrap_up" ? "The Planner wraps up, then the task fails" : "The task fails at once",
    ]);
  if (project.supervise_interval_seconds != null)
    rows.push([
      "Planner supervision",
      project.supervise_interval_seconds === 0 ? "Off" : `Every ${project.supervise_interval_seconds} s`,
    ]);
  if (project.step_workspaces === "worktree")
    rows.push(["Steps at the same time", "A git worktree each, merged into the branch when accepted"]);
  if (project.task_workspaces === "worktree") rows.push(["Where tasks run", "In a git worktree of the directory"]);
  if (project.workspace_links?.length) rows.push(["Linked into Looper's worktrees", project.workspace_links.join(", ")]);
  if (project.verification_paths?.length) rows.push(["Extra files for verification", project.verification_paths.join(", ")]);
  if (project.operator_notes === "off") rows.push(["Operator's notes", "Not given to the agents"]);
  if (project.max_step_retries != null)
    rows.push(["Retries per step", String(project.max_step_retries)]);
  if (project.planner_roles === "on") rows.push(["Planner roles", "On"]);
  if (project.dependency_conditions === "on") rows.push(["Dependency conditions", "On"]);
  if (project.wait_commands === "on") rows.push(["Wait commands", "On"]);
  if (project.role_text_max_chars != null)
    rows.push(["Role text limit", `${project.role_text_max_chars.toLocaleString()} characters`]);
  if (project.user_gates === "off") rows.push(["User gates", "Off"]);
  if (project.user_gates !== "off" && project.gate_reminder_hours != null)
    rows.push([
      "Gate reminders",
      project.gate_reminder_hours === 0 ? "None" : `Every ${project.gate_reminder_hours} h`,
    ]);
  if (project.agent_room === "off") rows.push(["Agent room", "Off"]);
  if (project.vault === "on") rows.push(["Knowledge vault", "On"]);
  const roomLimits = ROOM_LIMITS.filter(({ field }) => project[field] != null)
    .map(({ field, label }) => `${label} ${project[field]!.toLocaleString()}`);
  if (roomLimits.length) rows.push(["Agent room limits", roomLimits.join(" · ")]);
  if (project.advisor === "on") {
    const limits = ADVISOR_LIMITS.filter(({ field }) => project[field] != null)
      .map(({ field, label }) => `${label} ${project[field]!.toLocaleString()}`);
    if (project.advisor_fallback_profile) limits.push(`Fallback ${project.advisor_fallback_profile}`);
    if (project.advisor_internal_domains?.length) limits.push(`Internal domains ${project.advisor_internal_domains.join(", ")}`);
    rows.push(["Advisor", limits.length ? `On · ${limits.join(" · ")}` : "On"]);
  }
  if (project.distill_lessons !== "off")
    rows.push([
      "Lessons",
      project.distill_lessons === "draft"
        ? "A draft to review in Knowledge when a task completes"
        : "Written into knowledge when a task completes",
    ]);
  return rows;
}

const PROJECT_ROLES = [
  ["planner", "Planner"],
  ["worker", "Worker"],
  ["reviewer", "Reviewer"],
] as const;

/** What the project's agents run with: each role's Agent Profile, its spend cap per run when any has one, and which
 * roles this project gives a harness of their own. */
function agentRows(settings: ProjectAgentSettings): [string, string][] {
  const each = (show: (role: ProjectRole) => string) =>
    PROJECT_ROLES.map(([role, label]) => `${label} ${show(role)}`).join(" · ");
  const effective = (role: ProjectRole) => settings.roles[role].effective;
  const rows: [string, string][] = PROJECT_ROLES.map(([role, label]) => [label, profileName(effective(role).profile.value)]);
  if (PROJECT_ROLES.some(([role]) => effective(role).run_budget_usd.value != null))
    rows.push(["Spend cap per run", each((role) => {
      const cap = effective(role).run_budget_usd.value;
      return cap == null ? "none" : formatUsd(cap);
    })]);
  const harness = PROJECT_ROLES.filter(([role]) =>
    ["project", "role_project"].includes(effective(role).harness_prompt.source),
  ).map(([, label]) => label);
  rows.push(["Harness", harness.length ? `set in this project for ${harness.join(", ")}` : "from Settings → Roles"]);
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
  const agents = useLoad(() => fetchProjectAgentSettings(project.project_id), project.project_id);
  return (
    <OverviewCard
      title={AGENT_PROFILE.plural}
      action={<CardLink onClick={onOpen}>Change in {AGENT_PROFILE.plural}</CardLink>}
    >
      {agents?.data ? <Rows rows={agentRows(agents.data)} /> : <Loading error={agents?.error} />}
    </OverviewCard>
  );
}

function ExecutionCard({ project, onOpen }: { project: Project; onOpen: () => void }) {
  const rows = executionRows(project);
  return (
    <OverviewCard title="Execution" action={<CardLink onClick={onOpen}>Change in Settings</CardLink>}>
      {rows.length === 0 ? (
        <p className="text-xs text-muted-foreground">Nothing set: this project&apos;s tasks run with the defaults.</p>
      ) : (
        <Rows rows={rows} />
      )}
    </OverviewCard>
  );
}

function Overview({ project, onTab }: { project: Project; onTab: (tab: Tab) => void }) {
  return (
    // One column below lg that the cards cannot widen: an implicit column grows to their widest unwrapped row.
    <div className="grid grid-cols-[minmax(0,1fr)] gap-4 lg:grid-cols-2">
      <TasksCard project={project} />
      <OverviewCard title="Background" action={<CardLink onClick={() => onTab("settings")}>Edit in Settings</CardLink>}>
        {project.background ? (
          <ClampedText
            key={project.background}
            text={project.background}
            className="font-mono text-xs leading-relaxed text-foreground/80"
          />
        ) : (
          <p className="text-xs text-muted-foreground">
            No background. It is what every agent on this project should know.
          </p>
        )}
      </OverviewCard>
      <KnowledgeCard project={project} onOpen={() => onTab("knowledge")} />
      <SkillsCard project={project} onOpen={() => onTab("skills")} />
      <AgentProfilesCard project={project} onOpen={() => onTab(AGENT_PROFILE.slug)} />
      <ExecutionCard project={project} onOpen={() => onTab("settings")} />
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
              Project <span className="font-mono">{projectId}</span> does not exist.
            </span>
            <Button type="button" variant="outline" size="sm" onClick={() => (window.location.hash = "tasks")}>
              Show all tasks
            </Button>
          </div>
        ) : error && !projects ? (
          <p role="alert" className="text-sm text-destructive">{error}</p>
        ) : (
          <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" aria-label="Loading" />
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
            <span className="break-all font-mono text-foreground/80" title="Default directory">{project.work_dir}</span>
          ) : (
            <span>No default directory</span>
          )}
          <span aria-hidden="true">·</span>
          <a href={tasksHref(project.project_id)} className="inline-flex items-center underline-offset-2 hover:text-foreground hover:underline pointer-coarse:min-h-11">
            {project.task_count} {project.task_count === 1 ? "task" : "tasks"}
            {project.active_count > 0 && `, ${project.active_count} active`}
          </a>
        </p>
      </header>

      <TabStrip label="Project" selected={tab} className="gap-1 border-b border-border [--gutter:--spacing(6)]">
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
            {t.label}
          </button>
        ))}
      </TabStrip>

      <div id="project-tabpanel" role="tabpanel" aria-labelledby={`project-tab-${tab}`}>
        {tab === "overview" && <Overview project={project} onTab={openTab} />}
        {tab === "knowledge" && <ProjectKnowledgeSection projectId={project.project_id} openDraftId={focus} />}
        {tab === "skills" && <ProjectSkillsSection projectId={project.project_id} />}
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
            <ProjectWorkspaceEnvCard projectId={project.project_id} />
          </div>
        )}
      </div>
    </div>
  );
}
