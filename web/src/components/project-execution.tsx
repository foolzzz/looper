import { WorkflowField, useWorkflows } from "@/components/workflows";
import type { Project, ProjectExecution, ProjectUpdate } from "@/lib/api";
import { Switch } from "@/components/ui/switch";
import { Input } from "@/components/ui/input";
import { useLocale } from "@/lib/i18n";
import { ADVISOR_LIMITS, ROOM_LIMITS } from "@/lib/room";

const SUBAGENT_LIMITS = [
  { field: "subagent_budget_usd", label: "Budget per sub-agent (USD)", min: 0.01, max: 5, fallback: "0.50", help: "Inherits the Explorer role's budget, then 0.50 USD." },
  { field: "subagent_task_budget_usd", label: "Sub-agent budget per task (USD)", min: 0.01, max: 50, fallback: "3.00", help: "Total explorer spend in one task." },
  { field: "subagents_per_run", label: "Sub-agents per run", min: 0, max: 20, fallback: "4", help: "How many one Planner turn or Worker run may spawn." },
  { field: "subagents_per_task", label: "Sub-agents per task", min: 0, max: 100, fallback: "20", help: "How many the task may spawn in all." },
] as const;
function limitError(value: string | undefined, min: number, max: number) {
  if (!value?.trim()) return "";
  const number = Number(value);
  return !Number.isFinite(number) || number < min || number > max || (Number.isInteger(min) && !Number.isInteger(number))
    ? `Use ${min}–${max}${Number.isInteger(min) ? " whole sub-agents" : " USD"}, or leave empty for the default.` : "";
}

/** The execution settings as the editor holds them: text, "" = inherit; a list is one item per line. */
export type ExecutionDraft = Record<keyof ProjectExecution, string>;

const FIELDS: (keyof ProjectExecution)[] = [
  "task_budget_usd",
  "task_budget_action",
  "supervise_interval_seconds",
  "review_policy",
  "distill_lessons",
  "step_workspaces",
  "workspace_links",
  "verification_paths",
  "max_step_retries",
  "planner_roles",
  "wait_commands",
  "dependency_conditions",
  "default_workflow",
  "role_text_max_chars",
  "user_gates",
  "gate_reminder_hours",
  "task_workspaces",
  "operator_notes",
  "agent_room",
  "vault",
  ...ROOM_LIMITS.map((limit) => limit.field),
  "subagents",
  ...SUBAGENT_LIMITS.map((limit) => limit.field),
  "advisor",
  ...ADVISOR_LIMITS.map((limit) => limit.field),
  "advisor_fallback_profile",
  "advisor_internal_domains",
];
const NUMBERS = new Set<keyof ProjectExecution>([
  ...SUBAGENT_LIMITS.map((limit) => limit.field),
  "task_budget_usd",
  "supervise_interval_seconds",
  "max_step_retries",
  "role_text_max_chars",
  "gate_reminder_hours",
  ...ROOM_LIMITS.map((limit) => limit.field),
  ...ADVISOR_LIMITS.map((limit) => limit.field),
]);

const LISTS = new Set<keyof ProjectExecution>(["workspace_links", "verification_paths", "advisor_internal_domains"]);

export function executionDraft(project: Project): ExecutionDraft {
  const text = (value: unknown) => (value == null ? "" : Array.isArray(value) ? value.join("\n") : String(value));
  return Object.fromEntries(FIELDS.map((f) => [f, text(project[f])])) as ExecutionDraft;
}

/** A list field's lines, without blank ones; null when there are none. */
const lines = (value: string) => {
  const items = value.split("\n").map((line) => line.trim()).filter(Boolean);
  return items.length ? items : null;
};

/** The settings that changed, as the API takes them: "" is null; a number that does not parse is sent as
 * typed, so the server's 400 explains it. */
export function executionChanges(draft: ExecutionDraft, project: Project): ProjectUpdate {
  const before = executionDraft(project);
  const changes: ProjectUpdate = {};
  for (const field of FIELDS) {
    const value = draft[field].trim();
    if (value === before[field]) continue;
    const number = Number(value);
    (changes as Record<string, unknown>)[field] = LISTS.has(field)
      ? lines(value)
      : value === "" ? null : NUMBERS.has(field) && Number.isFinite(number) ? number : value;
  }
  return changes;
}

const SELECT =
  "flex h-9 pointer-coarse:h-11 w-full rounded-md border border-input bg-transparent px-3 py-1 text-sm text-foreground";

/** A project's execution settings in its editor; an empty field inherits. */
export function ProjectExecutionFields({
  idPrefix,
  draft,
  onChange,
}: {
  idPrefix: string;
  draft: ExecutionDraft;
  onChange: (draft: ExecutionDraft) => void;
}) {
  const { tx } = useLocale();
  const workflows = useWorkflows();
  const set = (field: keyof ProjectExecution) => (e: { target: { value: string } }) =>
    onChange({ ...draft, [field]: e.target.value });
  const label = (field: keyof ProjectExecution, text: string) => (
    <label htmlFor={`${idPrefix}-${field}`} className="text-xs font-medium text-muted-foreground">
      {text}
    </label>
  );
  return (
    <fieldset className="space-y-3 rounded-md border border-border px-3 py-3">
      <legend className="px-1 text-xs font-medium text-muted-foreground">Execution</legend>
      <p className="text-xs text-muted-foreground">
        How this project&apos;s Workers and Reviewers run. Empty fields inherit; changes apply to the next run.
      </p>
      {workflows.error && <p role="alert" className="text-xs text-destructive">{workflows.error}</p>}
      <div className="grid gap-3 sm:grid-cols-2">
        <div className="space-y-1">
          {label("review_policy", "Review")}
          <select id={`${idPrefix}-review_policy`} value={draft.review_policy} onChange={set("review_policy")} className={SELECT}>
            <option value="">Inherit: the Planner decides</option>
            <option value="planner">The Planner decides</option>
            <option value="all">Every step goes to the Reviewer</option>
          </select>
        </div>
        <div className="space-y-1">
          {label("task_budget_usd", "Spend cap per task (USD)")}
          <Input
            id={`${idPrefix}-task_budget_usd`}
            inputMode="decimal"
            value={draft.task_budget_usd}
            onChange={set("task_budget_usd")}
            placeholder="No cap"
          />
        </div>
        <div className="space-y-1">
          {label("task_budget_action", "At the task cap")}
          <select
            id={`${idPrefix}-task_budget_action`}
            value={draft.task_budget_action}
            onChange={set("task_budget_action")}
            className={SELECT}
          >
            <option value="">Inherit: fail the task at once</option>
            <option value="fail">Fail the task at once</option>
            <option value="wrap_up">Let the Planner wrap up, then fail</option>
            <option value="ask">先问你继续还是停（花费守卫启用限制时生效）</option>
          </select>
        </div>
        <div className="space-y-1">
          {label("supervise_interval_seconds", "Planner supervision interval (s)")}
          <Input
            id={`${idPrefix}-supervise_interval_seconds`}
            inputMode="numeric"
            value={draft.supervise_interval_seconds}
            onChange={set("supervise_interval_seconds")}
            placeholder="Inherit (0 = off)"
          />
        </div>
        <div className="space-y-1">
          {label("max_step_retries", "Retries per step")}
          <Input
            id={`${idPrefix}-max_step_retries`}
            inputMode="numeric"
            value={draft.max_step_retries}
            onChange={set("max_step_retries")}
            placeholder="Inherit: 2 (0–20)"
          />
        </div>
        <div className="space-y-1">
          {label("distill_lessons", "Lessons when a task completes")}
          <select
            id={`${idPrefix}-distill_lessons`}
            value={draft.distill_lessons}
            onChange={set("distill_lessons")}
            aria-describedby={`${idPrefix}-distill_lessons-help`}
            className={SELECT}
          >
            <option value="off">Off</option>
            <option value="draft">Save a draft to review in Knowledge</option>
            <option value="write">Write into knowledge</option>
          </select>
          <p id={`${idPrefix}-distill_lessons-help`} className="text-xs text-muted-foreground">
            The Planner turns the task&apos;s findings into a lessons document. Agents see a draft only after you
            confirm it on the Knowledge tab.
          </p>
        </div>
        <div className="space-y-1">
          {label("step_workspaces", "Steps that run at the same time")}
          <select
            id={`${idPrefix}-step_workspaces`}
            value={draft.step_workspaces}
            onChange={set("step_workspaces")}
            aria-describedby={`${idPrefix}-step_workspaces-help`}
            className={SELECT}
          >
            <option value="">Inherit: share the task directory</option>
            <option value="shared">Share the task directory</option>
            <option value="worktree">A git worktree each</option>
          </select>
          <p id={`${idPrefix}-step_workspaces-help`} className="text-xs text-muted-foreground">
            In a git checkout on a branch, each such step works on a branch of its own. Accepted, it is merged into
            the task directory&apos;s branch with a merge commit, after its leftovers are committed.
          </p>
        </div>
        <div className="space-y-1">
          {label("workspace_links", "Linked into Looper's worktrees")}
          <textarea
            id={`${idPrefix}-workspace_links`}
            value={draft.workspace_links}
            onChange={set("workspace_links")}
            aria-describedby={`${idPrefix}-workspace_links-help`}
            placeholder={".venv\n.env"}
            rows={3}
            spellCheck={false}
            className="flex w-full rounded-md border border-input bg-transparent px-3 py-1.5 font-mono text-sm text-foreground"
          />
          <p id={`${idPrefix}-workspace_links-help`} className="text-xs text-muted-foreground">
            One path per line, relative to the directory: ignored local state a worktree would lack. In a task&apos;s
            worktree each is a link to the workspace&apos;s own, in a step&apos;s to the task directory&apos;s; shared,
            and never committed.
          </p>
        </div>
        <div className="space-y-1">
          {label("verification_paths", "Extra files for verification")}
          <textarea
            id={`${idPrefix}-verification_paths`}
            value={draft.verification_paths}
            onChange={set("verification_paths")}
            aria-describedby={`${idPrefix}-verification_paths-help`}
            placeholder={".env\nstaging/config"}
            rows={3}
            spellCheck={false}
            className="flex w-full rounded-md border border-input bg-transparent px-3 py-1.5 font-mono text-sm text-foreground"
          />
          <p id={`${idPrefix}-verification_paths-help`} className="text-xs text-muted-foreground">
            One ignored path per line, relative to the source directory. Workflow verification gets read-only copies
            of these paths and the linked paths above in its private checkout.
          </p>
        </div>
        <div className="space-y-1">
          {label("task_workspaces", "Where tasks run")}
          <select
            id={`${idPrefix}-task_workspaces`}
            value={draft.task_workspaces}
            onChange={set("task_workspaces")}
            aria-describedby={`${idPrefix}-task_workspaces-help`}
            className={SELECT}
          >
            <option value="">Inherit: in the directory itself</option>
            <option value="in_place">In the directory itself</option>
            <option value="worktree">In a git worktree of it</option>
          </select>
          <p id={`${idPrefix}-task_workspaces-help`} className="text-xs text-muted-foreground">
            For tasks that name no directory of their own. In a worktree a task works on a branch of its own, which it
            leaves to you to merge; your checkout is untouched.
          </p>
        </div>
        <div className="space-y-1">
          {label("operator_notes", "Operator's notes")}
          {/* Not set is on; there is no layer to inherit from. */}
          <select
            id={`${idPrefix}-operator_notes`}
            value={draft.operator_notes || "on"}
            onChange={set("operator_notes")}
            aria-describedby={`${idPrefix}-operator_notes-help`}
            className={SELECT}
          >
            <option value="off">Off</option>
            <option value="on">On</option>
          </select>
          <p id={`${idPrefix}-operator_notes-help`} className="text-xs text-muted-foreground">
            On unless you turn it off: the project&apos;s Planners, Workers and Reviewers get a read-only copy of your Claude Code notes
            (its auto memory) for the directory they work in, whichever runtime runs the step. Looper never changes them.
          </p>
        </div>
        <details
          data-legacy-planner-execution=""
          open={Boolean(draft.default_workflow || draft.planner_roles === "on" || draft.dependency_conditions === "on" || draft.wait_commands === "on")}
          className="rounded-md border border-border/75 bg-muted/20 px-3 py-2 sm:col-span-2"
        >
          <summary className="cursor-pointer text-xs font-medium text-muted-foreground hover:text-foreground">
            {tx("历史 Planner 与工作流设置（已下线，兼容只读）", "Legacy Planner & Workflow settings (deprecated — read-only compatibility)")}
          </summary>
          <div className="mt-3 grid gap-3 sm:grid-cols-2">
            <div className="sm:col-span-2">
              <WorkflowField rows={workflows.rows} label="Default workflow" value={draft.default_workflow || "none"} onChange={(key) => onChange({ ...draft, default_workflow: key === "none" ? "" : key })} />
            </div>
            <div className="space-y-1">
              {label("planner_roles", "Planner roles")}
              {/* Not set is off; there is no layer to inherit from. */}
              <select
                id={`${idPrefix}-planner_roles`}
                value={draft.planner_roles || "off"}
                onChange={set("planner_roles")}
                aria-describedby={`${idPrefix}-planner_roles-help`}
                className={SELECT}
              >
                <option value="off">Off</option>
                <option value="on">On</option>
              </select>
              <p id={`${idPrefix}-planner_roles-help`} className="text-xs text-muted-foreground">
                When on, legacy Planners may define roles for their steps: an Agent Profile from the
                project&apos;s allowed list, a role prompt and a harness.
              </p>
            </div>
            <div className="space-y-1">
              <div className="flex items-center justify-between gap-3">
                <span className="text-xs font-medium text-muted-foreground">Dependency conditions</span>
                <Switch label="Dependency conditions" checked={draft.dependency_conditions === "on"}
                  onChange={(checked) => onChange({ ...draft, dependency_conditions: checked ? "on" : "off" })} />
              </div>
              <p className="text-xs text-muted-foreground">
                Off by default. Lets legacy Planners start steps when all, any, or a chosen number of dependencies are ready.
              </p>
            </div>
            <div className="space-y-1">
              {label("wait_commands", "Wait commands")}
              <select
                id={`${idPrefix}-wait_commands`}
                value={draft.wait_commands || "off"}
                onChange={set("wait_commands")}
                aria-describedby={`${idPrefix}-wait_commands-help`}
                className={SELECT}
              >
                <option value="off">Off by default</option>
                <option value="on">On</option>
              </select>
              <p id={`${idPrefix}-wait_commands-help`} className="text-xs text-muted-foreground">
                Lets legacy Planners use a shell command as a wait&apos;s check. It runs as the server&apos;s user in the task&apos;s directory.
              </p>
            </div>
          </div>
        </details>
        <div className="space-y-1">
          {label("role_text_max_chars", "Role text limit (characters)")}
          <Input
            id={`${idPrefix}-role_text_max_chars`}
            inputMode="numeric"
            value={draft.role_text_max_chars}
            onChange={set("role_text_max_chars")}
            aria-describedby={`${idPrefix}-role_text_max_chars-help`}
            placeholder="8,000 (500–20,000)"
          />
          <p id={`${idPrefix}-role_text_max_chars-help`} className="text-xs text-muted-foreground">
            The most characters a role&apos;s prompt and its harness may each have.
          </p>
        </div>
        <div className="space-y-1">
          {label("user_gates", "User gates")}
          {/* Not set is on; there is no layer to inherit from. */}
          <select
            id={`${idPrefix}-user_gates`}
            value={draft.user_gates || "on"}
            onChange={set("user_gates")}
            aria-describedby={`${idPrefix}-user_gates-help`}
            className={SELECT}
          >
            <option value="off">Off</option>
            <option value="on">On</option>
          </select>
          <p id={`${idPrefix}-user_gates-help`} className="text-xs text-muted-foreground">
            When on, the project&apos;s Planners may stop part of the plan to ask you what only you can decide; the
            rest of the plan goes on. Tasks a schedule starts never do.
          </p>
        </div>
        <div className="space-y-1">
          {label("gate_reminder_hours", "Gate reminders (hours)")}
          <Input
            id={`${idPrefix}-gate_reminder_hours`}
            inputMode="numeric"
            value={draft.gate_reminder_hours}
            onChange={set("gate_reminder_hours")}
            aria-describedby={`${idPrefix}-gate_reminder_hours-help`}
            placeholder="24 (0 = none, at most 168)"
          />
          <p id={`${idPrefix}-gate_reminder_hours-help`} className="text-xs text-muted-foreground">
            Hours between the reminders of a gate that waits for you, noted in its discussion.
          </p>
        </div>
        <div className="space-y-1">
          {label("agent_room", "Agent room")}
          {/* Not set is on: the one switch here that is on by default. */}
          <select
            id={`${idPrefix}-agent_room`}
            value={draft.agent_room || "on"}
            onChange={set("agent_room")}
            aria-describedby={`${idPrefix}-agent_room-help`}
            className={SELECT}
          >
            <option value="on">On</option>
            <option value="off">Off</option>
          </select>
          <p id={`${idPrefix}-agent_room-help`} className="text-xs text-muted-foreground">
            Lets the task&apos;s agents message each other through Looper&apos;s room tools; on by default.
          </p>
        </div>
        <div className="space-y-1">
          {label("vault", "Knowledge vault")}
          <select
            id={`${idPrefix}-vault`}
            value={draft.vault || "off"}
            onChange={set("vault")}
            aria-describedby={`${idPrefix}-vault-help`}
            className={SELECT}
          >
            <option value="off">Off</option>
            <option value="on">On</option>
          </select>
          <p id={`${idPrefix}-vault-help`} className="text-xs text-muted-foreground">
            Lets the task&apos;s agents read the knowledge vault set in Settings → Knowledge vault and write in its
            writable folders; off by default.
          </p>
        </div>
        <fieldset className="rounded-md border border-border px-3 py-3 sm:col-span-2">
          <legend className="px-1 text-xs font-medium text-muted-foreground">Agent room limits</legend>
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {ROOM_LIMITS.map(({ field, label: text, help, min, max, fallback }) => (
              <div key={field} className="space-y-1">
                {label(field, text)}
                <Input
                  id={`${idPrefix}-${field}`}
                  inputMode={Number.isInteger(min) ? "numeric" : "decimal"}
                  value={draft[field]}
                  onChange={set(field)}
                  aria-describedby={`${idPrefix}-${field}-help`}
                  placeholder={`${fallback.toLocaleString()} (${min.toLocaleString()}–${max.toLocaleString()})`}
                />
                <p id={`${idPrefix}-${field}-help`} className="text-xs text-muted-foreground">
                  {help} {min.toLocaleString()}–{max.toLocaleString()}; default {fallback.toLocaleString()}.
                </p>
              </div>
            ))}
          </div>
        </fieldset>
        <fieldset className="rounded-md border border-border px-3 py-3 sm:col-span-2">
          <legend className="px-1 text-xs font-medium text-muted-foreground">Sub-agents</legend>
          <div className="flex items-center justify-between gap-3">
            <p className="text-xs text-muted-foreground">Off by default. When on, the Planner and Workers get spawn tools; explorers are read-only and cost money.</p>
            <Switch label="Sub-agents" checked={draft.subagents === "on"}
              onChange={(checked) => onChange({ ...draft, subagents: checked ? "on" : "off" })} />
          </div>
          <div className="mt-3 grid gap-3 sm:grid-cols-2">
            {SUBAGENT_LIMITS.map(({ field, label: text, min, max, fallback, help }) => {
              const error = limitError(draft[field], min, max);
              return <div key={field} className="space-y-1">
                {label(field, text)}
                <Input id={`${idPrefix}-${field}`} value={draft[field] ?? ""} onChange={set(field)}
                  inputMode={Number.isInteger(min) ? "numeric" : "decimal"} aria-invalid={!!error}
                  aria-describedby={`${idPrefix}-${field}-help${error ? ` ${idPrefix}-${field}-error` : ""}`}
                  placeholder={`${fallback} (${min}–${max})`} />
                <p id={`${idPrefix}-${field}-help`} className="text-xs text-muted-foreground">{help}</p>
                {error && <p id={`${idPrefix}-${field}-error`} role="alert" className="text-xs text-destructive">{error}</p>}
              </div>;
            })}
          </div>
        </fieldset>
        <div className="space-y-1">
          {label("advisor", "Advisor")}
          <select
            id={`${idPrefix}-advisor`}
            value={draft.advisor || "off"}
            onChange={set("advisor")}
            aria-describedby={`${idPrefix}-advisor-help`}
            className={SELECT}
          >
            <option value="off">Off</option>
            <option value="on">On</option>
          </select>
          <p id={`${idPrefix}-advisor-help`} className="text-xs text-muted-foreground">
            Lets the task&apos;s Planner ask an outside model, through an abstract request that is checked before it
            is sent: when it plans and at its decisions, as it judges, and always before a step it marks critical
            starts. Its model is the Advisor role&apos;s (Settings → Roles); off by default.
          </p>
        </div>
        {draft.advisor === "on" && (
          <fieldset className="rounded-md border border-border px-3 py-3 sm:col-span-2">
            <legend className="px-1 text-xs font-medium text-muted-foreground">Advisor limits</legend>
            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
              {ADVISOR_LIMITS.map(({ field, label: text, help, min, max, fallback }) => (
                <div key={field} className="space-y-1">
                  {label(field, text)}
                  <Input
                    id={`${idPrefix}-${field}`}
                    inputMode={Number.isInteger(min) ? "numeric" : "decimal"}
                    value={draft[field]}
                    onChange={set(field)}
                    aria-describedby={`${idPrefix}-${field}-help`}
                    placeholder={`${fallback?.toLocaleString() ?? "No limit"} (${min.toLocaleString()}–${max.toLocaleString()})`}
                  />
                  <p id={`${idPrefix}-${field}-help`} className="text-xs text-muted-foreground">
                    {help} {min.toLocaleString()}–{max.toLocaleString()}; default{" "}
                    {fallback == null ? "no limit" : fallback.toLocaleString()}.
                  </p>
                </div>
              ))}
              <div className="space-y-1 sm:col-span-2">
                {label("advisor_fallback_profile", "Fallback Agent Profile")}
                <Input
                  id={`${idPrefix}-advisor_fallback_profile`}
                  value={draft.advisor_fallback_profile}
                  onChange={set("advisor_fallback_profile")}
                  aria-describedby={`${idPrefix}-advisor_fallback_profile-help`}
                  placeholder="None"
                  spellCheck={false}
                />
                <p id={`${idPrefix}-advisor_fallback_profile-help`} className="text-xs text-muted-foreground">
                  An Agent Profile&apos;s name for the advisor when its own cannot run. Kept for later: consults do
                  not use it yet.
                </p>
              </div>
              <div className="space-y-1 sm:col-span-2">
                {label("advisor_internal_domains", "Internal domains")}
                <textarea
                  id={`${idPrefix}-advisor_internal_domains`}
                  value={draft.advisor_internal_domains}
                  onChange={set("advisor_internal_domains")}
                  aria-describedby={`${idPrefix}-advisor_internal_domains-help`}
                  placeholder={"corp.example\nbuild.internal"}
                  rows={3}
                  spellCheck={false}
                  className="flex w-full rounded-md border border-input bg-transparent px-3 py-1.5 font-mono text-sm text-foreground"
                />
                <p id={`${idPrefix}-advisor_internal_domains-help`} className="text-xs text-muted-foreground">
                  One domain per line, at most 20: a request that names one of them or its subdomains is sent back
                  before it reaches the advisor, as a URL would be.
                </p>
              </div>
            </div>
          </fieldset>
        )}
      </div>
    </fieldset>
  );
}
