import { OutsideModeBadge } from "@/components/outside-mode-badge";
import { Bot, ChevronRight, Loader2 } from "lucide-react";
import { TaskAgentsSection } from "@/components/task-agents";
import { LlmRequestExport } from "@/components/llm-request-export";
import { Badge } from "@/components/ui/badge";
import {
  runProfile,
  type LlmRecord,
  type PlannerRole,
  type TaskAgents,
  type TaskDetail,
  type TaskLimitRole,
  type TaskRole,
  type TaskStep,
} from "@/lib/api";
import { formatWhen, type TaskRuns } from "@/lib/node-cards";
import { consultRunTree } from "@/lib/consults";
import { roleLabel } from "@/lib/runtime-catalog";
import { AGENT_PROFILE } from "@/lib/settings-pages";
import { profileName } from "@/lib/use-registry";
import { cn } from "@/lib/utils";
import { historyHref, sourceName } from "@/pages/agent-history";

const ROLES: TaskRole[] = ["planner", "worker", "reviewer"];

/** The task's Agent Profile per role on one line, opening the Agents tab. */
export function TaskAgentsSummary({ agents, onOpen }: { agents: TaskAgents; onOpen: () => void }) {
  return (
    <button
      type="button"
      onClick={onOpen}
      className="flex min-h-11 w-full flex-wrap items-center gap-x-4 gap-y-1 rounded-lg border border-border bg-card px-4 py-2 text-left text-xs transition-colors hover:bg-accent/50 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring motion-reduce:transition-none"
    >
      <Bot className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden="true" />
      {ROLES.map((role) => (
        <span key={role}>
          <span className="text-muted-foreground">{roleLabel(role)}: </span>
          <span className="font-mono text-foreground">{profileName(agents.roles[role].profile.value)}</span>
        </span>
      ))}
      <span className="ml-auto flex items-center gap-0.5 font-medium text-primary">
        Agents
        <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />
      </span>
    </button>
  );
}

/** A Planner-defined role's Agent Profile: its own, else its kind's built-in role's; one the project no longer allows
 * is marked, as it runs with the built-in role's. */
export function RoleProfile({ role }: { role: PlannerRole }) {
  const builtin = role.kind === "work" ? "Worker" : "Reviewer";
  return (
    <>
      <span className="text-xs">
        <span className="text-muted-foreground">Profile</span>{" "}
        {role.profile ? role.profile.name : `as the built-in ${builtin}`}
      </span>
      {role.profile && !role.profile.allowed && (
        <Badge variant="warning" title={`The project no longer allows this profile: it runs as the built-in ${builtin}'s`}>
          not allowed now
        </Badge>
      )}
    </>
  );
}

/** One run of one of the task's steps: the step, what it ran as, the Agent Profile it ran on and where that came
 * from. */
export interface StepRun {
  id: number;
  agentId: string;
  /** null: a step that is not in the task's plan now (a start over replaced it), or a run that recorded none. */
  step: TaskStep | null;
  /** "Worker" or "Reviewer", or the Planner-defined role it ran as ("tester · work"). */
  role: string;
  /** It ran as a role the Planner defined (named in mono). */
  definedRole: boolean;
  /** null: a run recorded before Agent Profiles. */
  profile: string | null;
  source: string | null;
  status: LlmRecord["status"];
  modeSelection?: LlmRecord["mode_selection"];
}

/** The task's Worker and Reviewer runs (each role's records as `runs.list` answers for it) by step (in
 * plan order), then by when each started. */
export function stepRuns(steps: TaskStep[], records: Record<TaskLimitRole, LlmRecord[]>): StepRun[] {
  const byId = new Map(steps.map((step) => [step.id, step]));
  const stepOf = (record: LlmRecord) => byId.get(record.metadata?.step_id ?? "") ?? null;
  const order = (record: LlmRecord) => stepOf(record)?.step_index ?? Number.MAX_SAFE_INTEGER;
  const runs = (["worker", "reviewer"] as const).flatMap((role) => records[role].map((record) => ({ role, record })));
  return runs
    .sort(({ record: a }, { record: b }) => order(a) - order(b) || a.created_at.localeCompare(b.created_at) || a.id - b.id)
    .map(({ role, record }) => {
      const profile = runProfile(record);
      const defined = record.metadata?.prompt_layers?.task_role;
      return {
        id: record.id,
        agentId: record.agent_id,
        step: stepOf(record),
        role: defined ? `${defined.id} · ${defined.kind}` : roleLabel(role),
        definedRole: !!defined,
        profile: profile && profileName({ name: profile.name, effort: record.metadata?.model_choice?.effort ?? null }),
        source: profile && sourceName(record.metadata?.presentation?.sources.profile),
        status: record.status,
        ...(record.mode_selection && { modeSelection: record.mode_selection }),
      };
    });
}

const STATUS_VARIANTS: Record<LlmRecord["status"], "success" | "destructive" | "warning"> = {
  completed: "success",
  failed: "destructive",
  running: "warning",
  interrupted: "warning",
};

const CELL = "px-4 py-2 align-top";

export function StepRunsTable({ runs, taskId }: { runs: StepRun[]; taskId: string }) {
  return (
    <div className="overflow-x-auto rounded-lg border border-border bg-card">
      <table className="w-full whitespace-nowrap text-left text-xs">
        <thead className="text-muted-foreground">
          <tr>
            {["Step", "Role", AGENT_PROFILE.name, "Source", "Status", "Run"].map((name) => (
              <th key={name} scope="col" className="px-4 py-2 font-medium">
                {name}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="divide-y divide-border border-t border-border">
          {runs.map((run) => (
            <tr key={run.id}>
              <td className={CELL} title={run.step?.instruction}>
                {run.step ? (
                  <>
                    <span className="text-muted-foreground">#{run.step.step_index + 1}</span>{" "}
                    <span className="font-mono">{run.step.step_key}</span>
                  </>
                ) : (
                  <span className="text-muted-foreground">not in the plan now</span>
                )}
              </td>
              <td className={cn(CELL, run.definedRole && "font-mono")}>{run.role}</td>
              <td className={cn(CELL, "font-mono")}>{run.profile ?? <span className="text-muted-foreground">not recorded</span>}</td>
              <td className={CELL}>{run.source ?? "–"} <OutsideModeBadge selection={run.modeSelection} /></td>
              <td className={CELL}>
                <Badge variant={STATUS_VARIANTS[run.status]}>{run.status}</Badge>
              </td>
              <td className={CELL}>
                <a
                  href={historyHref(run.agentId, taskId)}
                  title="Open this run's history"
                  className="font-mono text-muted-foreground underline decoration-dotted underline-offset-2 hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                >
                  {run.agentId}
                </a>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** What each of the task's step runs ran on. */
function StepRuns({ task, records, error }: { task: TaskDetail; records: TaskRuns | null; error: string }) {
  const steps = task.steps || [];
  const runs = records ? stepRuns(steps, records) : [];
  return (
    <section aria-labelledby="task-step-runs-title">
      <h3 id="task-step-runs-title" className="mb-1 text-sm font-semibold">
        What each step ran on
      </h3>
      <p className="mb-2 text-xs text-muted-foreground">
        Every Worker and Reviewer run of the task's steps, with the {AGENT_PROFILE.name} it ran on and where that came
        from. A run keeps the profile it started with.
      </p>
      {error && (
        <p role="alert" className="text-xs text-destructive">
          Could not read the runs: {error}
        </p>
      )}
      {!records && !error && (
        <p className="flex items-center gap-1.5 text-xs text-muted-foreground">
          <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
          Reading the runs…
        </p>
      )}
      {records && runs.length === 0 && <p className="text-xs text-muted-foreground">No step has run yet.</p>}
      {runs.length > 0 && <StepRunsTable runs={runs} taskId={task.task_id} />}
    </section>
  );
}

/** A run's line in the consults' run tree: what it ran as and on, its status, and a link to its history. */
function RunLine({ record, label, taskId }: { record: LlmRecord; label: string; taskId: string }) {
  const profile = runProfile(record);
  const on = profile ? profileName({ name: profile.name, effort: record.metadata?.model_choice?.effort ?? null })
    : record.model;
  return (
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
      <span className="font-medium">{label}</span>
      {on && <span className="font-mono text-muted-foreground">{on}</span>}
      <Badge variant={STATUS_VARIANTS[record.status]}>{record.status}</Badge>
      <OutsideModeBadge selection={record.mode_selection} />
      <span className="text-muted-foreground">{formatWhen(record.created_at)}</span>
      <a
        href={historyHref(record.agent_id, taskId)}
        title="Open this run's history"
        className="font-mono text-muted-foreground underline decoration-dotted underline-offset-2 hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
      >
        {record.agent_id}
      </a>
    </div>
  );
}

/** The consults' runs, each under the Planner run that asked: every round of the advisor and every check of a
 * request is a run of its own. Nothing in a task without consults. */
function ConsultRuns({ task, records }: { task: TaskDetail; records: TaskRuns | null }) {
  const tree = records?.consults?.length ? consultRunTree(records.planner, records.consults) : [];
  if (!tree.length) return null;
  return (
    <section aria-labelledby="task-consult-runs-title">
      <h3 id="task-consult-runs-title" className="mb-1 text-sm font-semibold">
        The advisor&apos;s runs
      </h3>
      <p className="mb-2 text-xs text-muted-foreground">
        Each round of the advisor and each check of the Planner&apos;s request (advice check), under the Planner run
        that asked.
      </p>
      <ul className="divide-y divide-border rounded-lg border border-border bg-card">
        {tree.map(({ parent, runs }) => (
          <li key={parent?.id ?? "none"} className="space-y-1.5 px-4 py-2.5">
            {parent ? <RunLine record={parent} label="Planner" taskId={task.task_id} />
              : <p className="text-xs text-muted-foreground">Started by a Planner run that is not listed</p>}
            <ul aria-label={parent ? `Runs the Planner run ${parent.id} started` : "Runs without a listed Planner run"}
                className="ml-1.5 space-y-1.5 border-l border-border pl-3">
              {runs.map((run) => (
                <li key={run.record.id}>
                  <RunLine record={run.record} label={roleLabel(run.kind)} taskId={task.task_id} />
                </li>
              ))}
            </ul>
          </li>
        ))}
      </ul>
    </section>
  );
}

/** Explorer runs grouped under their persisted spawner; absent when the task has none. */
function ExplorerRuns({ task, records }: { task: TaskDetail; records: TaskRuns | null }) {
  const explorers = records?.explorers ?? [];
  if (!explorers.length) return null;
  const parents = [...records!.planner, ...records!.worker, ...records!.reviewer, ...(records!.consults ?? []).map((run) => run.record)];
  const parentIds = [...new Set(explorers.map((run) => run.parentId))];
  return <section aria-labelledby="task-explorer-runs-title">
    <h3 id="task-explorer-runs-title" className="mb-2 text-sm font-semibold">Sub-agent runs</h3>
    <ul className="divide-y divide-border rounded-lg border border-border bg-card">
      {parentIds.map((id) => {
        const parent = parents.find((record) => record.id === id);
        const consult = records!.consults?.find((run) => run.record === parent);
        const role = parent && (consult ? roleLabel(consult.kind) : records!.planner.includes(parent) ? "Planner" : records!.worker.includes(parent) ? "Worker" : "Reviewer");
        return <li key={id ?? "none"} className="space-y-2 px-4 py-3">
          {parent ? <RunLine record={parent} label={role!} taskId={task.task_id} /> : <p className="text-xs text-muted-foreground">Spawner run not listed</p>}
          <ul aria-label={`Runs run ${id ?? "unknown"} started`} className="ml-1.5 space-y-2 border-l border-border pl-3">
            {explorers.filter((run) => run.parentId === id).map((run) => <li key={run.record.id}><RunLine record={run.record} label="Explorer" taskId={task.task_id} /></li>)}
          </ul>
        </li>;
      })}
    </ul>
  </section>;
}

/** The roles the task's Planner defined, each with its kind and Agent Profile; their prompts and numbers are under
 * Overview → Roles. */
function DefinedRoles({ roles }: { roles: PlannerRole[] }) {
  return (
    <section aria-labelledby="task-defined-roles-title">
      <h3 id="task-defined-roles-title" className="mb-1 text-sm font-semibold">
        Roles the Planner defined
      </h3>
      <p className="mb-2 text-xs text-muted-foreground">
        A step that names one runs as it, on its {AGENT_PROFILE.name}; their prompts, versions and numbers are under
        Overview → Roles.
      </p>
      <ul className="divide-y divide-border rounded-lg border border-border bg-card">
        {roles.map((role) => (
          <li key={role.id} className="flex flex-wrap items-center gap-x-2 gap-y-1 px-4 py-2.5">
            <span className="break-all font-mono text-sm font-semibold">{role.id}</span>
            <Badge variant="outline">{role.kind === "work" ? "Work" : "Review"}</Badge>
            <RoleProfile role={role} />
          </li>
        ))}
      </ul>
    </section>
  );
}

/** Which agents the task runs on: each role's Agent Profile and limits (changed here until the task completes), the
 * roles its Planner defined, and what each step run ran on. */
export function TaskAgentsTab({ task, onAgents, runs = null, runsError = "" }: {
  task: TaskDetail;
  onAgents: (agents: TaskAgents) => void;
  /** The task's runs, read once by the page (`useTaskRuns`). */
  runs?: TaskRuns | null;
  runsError?: string;
}) {
  return (
    <div className="space-y-6 p-5">
      <LlmRequestExport filter={{ task_id: task.task_id }} checkVisibility />
      {task.agents && <TaskAgentsSection taskId={task.task_id} agents={task.agents} onSaved={onAgents} />}
      {task.roles?.length ? <DefinedRoles roles={task.roles} /> : null}
      <StepRuns task={task} records={runs} error={runsError} />
      <ConsultRuns task={task} records={runs} />
      <ExplorerRuns task={task} records={runs} />
    </div>
  );
}
