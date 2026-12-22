import { useCallback, useEffect, useId, useRef, useState } from "react";
import { Loader2, Plus, Trash2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { startRealtimeTopic } from "@/lib/polling";
import {
  EDIT_BOX,
  EditDelete,
  FormFooter,
  LABEL,
  RegistryList,
  Row,
  RowName,
  SELECT,
} from "@/components/registry-ui";
import {
  confirmManagerUpdate,
  ManagerUpdateConfirmation,
  createManager,
  deleteManager,
  deleteManagerTemplate,
  fetchManagerPersona,
  fetchManagers,
  fetchProjects,
  fetchRoleTemplates,
  putManagerTemplate,
  updateManager,
  updateManagerPersona,
  type ManagerAccessScope,
  type ManagerFields,
  type ManagerInfo,
  type ManagerRoutingMode,
  type ManagerTools,
  type Project,
  type TaskPolicy,
  type TaskScope,
  type TaskTemplate,
  type TaskTemplateFields,
  type TemplateInput,
} from "@/lib/api";
import { ManagerChatBindings, useManagerChatBindings } from "@/components/manager-chat-bindings";
import { ManagerSessions } from "@/components/manager-sessions";
import { ManagerCleanup } from "@/components/manager-cleanup";
import { ManagerInstalls } from "@/components/manager-installs";
import { DigitalEmployeeStudio } from "@/components/digital-employee-studio";
import { PromptDietWizard } from "@/components/prompt-diet-wizard";
import { digitalEmployeeDisplayName } from "@/components/work-agent-sessions";
import { listCapabilitySets, type Binding, type CapabilitySet } from "@/lib/chat-bindings-api";
import { MANAGER_EXAMPLE } from "@/lib/manager-example";
import { settingsHref } from "@/lib/settings-pages";
import { errorText, useAction } from "@/lib/use-action";
import { profileLabel, useRegistry } from "@/lib/use-registry";
import { formatUsd } from "@/lib/usage";
import { callV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";

const TEXTAREA =
  "w-full rounded-md border border-input bg-transparent p-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const POLL_MS = 5000;
const MAX_INPUTS = 10;
const NO_PROJECTS = "Its projects were deleted: it sees and creates no task until you choose them.";

type Reload = () => Promise<void>;

// --- Manager form ---

interface ManagerDraft {
  key: string;
  name: string;
  description: string;
  system_prompt: string;
  profile_id: string | null;
  tools: ManagerTools;
  task_scope: TaskScope;
  scope_project_ids: string[];
  task_policy: TaskPolicy;
  idle_timeout_seconds: string;
  routing_aliases: string;
  routing_hint: string;
  routing_mode: ManagerRoutingMode;
  access_scope: ManagerAccessScope;
  default_scope_id: string | null;
  routing_priority: string;
  enabled: boolean;
}

function parseAliases(raw: string): string[] {
  return raw
    .split(",")
    .map((item) => item.trim().replace(/^#/, "").trim().toLowerCase())
    .filter(Boolean);
}

function draftOf(manager: ManagerInfo | null): ManagerDraft {
  const initialName = manager
    ? manager.id === "manager"
      ? digitalEmployeeDisplayName(manager.name)
      : manager.name
    : "";
  return {
    key: "",
    name: initialName,
    description: manager?.description ?? "",
    system_prompt: manager?.system_prompt ?? "",
    profile_id: manager?.profile_id ?? null,
    tools: manager?.tools ?? "tasks",
    task_scope: manager?.task_scope ?? "own",
    scope_project_ids: [...(manager?.scope_project_ids ?? [])],
    task_policy: manager?.task_policy ?? "free",
    idle_timeout_seconds: String(manager?.idle_timeout_seconds ?? 1800),
    routing_aliases: (manager?.routing_aliases ?? []).join(", "),
    routing_hint: manager?.routing_hint ?? "",
    routing_mode: manager?.routing_mode ?? (manager?.builtin ? "global" : "explicit_only"),
    access_scope: manager?.access_scope ?? "operator_only",
    default_scope_id: manager?.default_scope_id ?? null,
    routing_priority: String(manager?.routing_priority ?? 100),
    enabled: manager?.enabled ?? true,
  };
}

function exampleDraft(): ManagerDraft {
  const { manager } = MANAGER_EXAMPLE;
  return {
    ...draftOf(null), ...manager,
    tools: manager.tools as ManagerTools,
    task_scope: manager.task_scope as TaskScope,
    task_policy: manager.task_policy as TaskPolicy,
  };
}

export function ManagerForm({
  manager,
  initial,
  reload,
  onDone,
  onCreated,
  hideRolesLink = false,
}: {
  manager: ManagerInfo | null;
  initial?: ManagerDraft;
  reload: Reload;
  onDone: () => void;
  onCreated?: (managerId: string) => void;
  hideRolesLink?: boolean;
}) {
  const id = useId();
  const { registry } = useRegistry();
  const [draft, setDraft] = useState<ManagerDraft>(initial ?? draftOf(manager));
  const [keyError, setKeyError] = useState("");
  const [confirmation, setConfirmation] = useState<V1PendingConfirmation | null>(null);
  const draftRevision = useRef(0);
  const [projects, setProjects] = useState<Project[]>([]);
  const [projectsError, setProjectsError] = useState("");
  const [capabilitySets, setCapabilitySets] = useState<CapabilitySet[]>([]);
  useEffect(() => {
    let alive = true;
    fetchProjects().then((list) => { if (alive) setProjects(list); })
      .catch((err) => { if (alive) setProjectsError(errorText(err)); });
    listCapabilitySets().then((sets) => {
      if (alive) setCapabilitySets(sets.filter((s) => s.id !== "full" && s.id !== "legacy"));
    }).catch(() => {});
    return () => { alive = false; };
  }, []);
  const action = useAction();
  const fixed = manager?.builtin ?? false;
  const set = (patch: Partial<ManagerDraft>) => {
    draftRevision.current += 1;
    setConfirmation(null);
    setDraft((d) => ({ ...d, ...patch }));
  };
  const profiles = (registry?.profiles ?? []).filter((p) => p.roles.includes("manager"));

  const save = async (e?: React.FormEvent) => {
    e?.preventDefault();
    setKeyError("");
    setConfirmation(null);
    const revision = draftRevision.current;
    const name = draft.name.trim();
    const description = draft.description.trim();
    if (manager && !draft.enabled && manager.enabled && manager.state.running
        && !confirm("Disabling stops this Manager now, also a reply under way.")) return;
    let keyRejected = false;
    let awaitingConfirmation = false;
    let createdId: string | null = null;
    const ok = await action.run(async () => {
      try {
        if (!fixed && draft.task_scope === "projects" && !draft.scope_project_ids.length
            && (manager?.task_scope !== "projects" || manager.scope_project_ids.length > 0)) {
          throw new Error("Choose at least one project.");
        }
        const idleTimeout = Number(draft.idle_timeout_seconds);
        if (!fixed && (!draft.idle_timeout_seconds.trim() || !Number.isInteger(idleTimeout)
            || (idleTimeout !== 0 && (idleTimeout < 60 || idleTimeout > 86400)))) {
          throw new Error("Idle timeout must be 0 (off) or a whole number from 60 to 86400 seconds.");
        }
        const aliases = parseAliases(draft.routing_aliases);
        const routingHint = draft.routing_hint.trim();
        const routingPriority = Number(draft.routing_priority);
        if (!draft.routing_priority.trim() || !Number.isInteger(routingPriority) || routingPriority < 0 || routingPriority > 1000) {
          throw new Error("Routing priority must be a whole number from 0 to 1000.");
        }
        if (!manager) {
          const { key, scope_project_ids, routing_aliases: _rawAliases, routing_hint: _rawHint, routing_priority: _rawPrio, ...rest } = draft;
          const created = await createManager({ key: key.trim(), ...rest,
            ...(draft.task_scope === "projects" ? { scope_project_ids } : {}),
            ...(aliases.length ? { routing_aliases: aliases } : {}),
            ...(routingHint ? { routing_hint: routingHint } : {}),
            routing_priority: routingPriority,
            name, description, idle_timeout_seconds: idleTimeout });
          createdId = created?.manager?.id || `manager-${key.trim()}`;
        } else if (fixed) {
          const changes: ManagerFields = { name, description };
          if (aliases.join(",") !== (manager.routing_aliases ?? []).join(",")) changes.routing_aliases = aliases;
          if (routingHint !== (manager.routing_hint ?? "")) changes.routing_hint = routingHint;
          if (draft.routing_mode !== (manager.routing_mode ?? "global")) changes.routing_mode = draft.routing_mode;
          if (draft.access_scope !== (manager.access_scope ?? "operator_only")) changes.access_scope = draft.access_scope;
          if (draft.default_scope_id !== (manager.default_scope_id ?? null)) changes.default_scope_id = draft.default_scope_id;
          if (routingPriority !== (manager.routing_priority ?? 100)) changes.routing_priority = routingPriority;
          await updateManager(manager.id, changes);
          if (name && name !== manager.name) {
            try {
              const persona = await fetchManagerPersona();
              if (persona.name?.trim()) {
                await updateManagerPersona({ ...persona, name: name.slice(0, 20) });
              }
            } catch {
              // Persona sync is best-effort; manager name update already succeeded.
            }
          }
        } else {
          const changes: ManagerFields = {};
          if (name !== manager.name) changes.name = name;
          if (description !== manager.description) changes.description = description;
          if (draft.system_prompt !== (manager.system_prompt ?? "")) changes.system_prompt = draft.system_prompt;
          if (draft.profile_id !== manager.profile_id) changes.profile_id = draft.profile_id;
          if (draft.tools !== manager.tools) changes.tools = draft.tools;
          const scopeChanged = draft.task_scope !== manager.task_scope;
          const projectsChanged = [...draft.scope_project_ids].sort().join(",") !== [...(manager.scope_project_ids ?? [])].sort().join(",");
          if (scopeChanged || (draft.task_scope === "projects" && projectsChanged)) {
            changes.task_scope = draft.task_scope;
            if (draft.task_scope === "projects") changes.scope_project_ids = draft.scope_project_ids;
          }
          if (draft.task_policy !== manager.task_policy) changes.task_policy = draft.task_policy;
          if (idleTimeout !== manager.idle_timeout_seconds) changes.idle_timeout_seconds = idleTimeout;
          if (aliases.join(",") !== (manager.routing_aliases ?? []).join(",")) changes.routing_aliases = aliases;
          if (routingHint !== (manager.routing_hint ?? "")) changes.routing_hint = routingHint;
          if (draft.routing_mode !== (manager.routing_mode ?? "explicit_only")) changes.routing_mode = draft.routing_mode;
          if (draft.access_scope !== (manager.access_scope ?? "operator_only")) changes.access_scope = draft.access_scope;
          if (draft.default_scope_id !== (manager.default_scope_id ?? null)) changes.default_scope_id = draft.default_scope_id;
          if (routingPriority !== (manager.routing_priority ?? 100)) changes.routing_priority = routingPriority;
          if (draft.enabled !== manager.enabled) changes.enabled = draft.enabled;
          await updateManager(manager.id, changes);
        }
      } catch (err) {
        if (err instanceof ManagerUpdateConfirmation) {
          awaitingConfirmation = true;
          if (revision === draftRevision.current) setConfirmation(err.confirmation);
          return;
        }
        // The Switch returns to off when the enabled limit refused it.
        if (draft.enabled && /enabled/i.test(errorText(err))) set({ enabled: false });
        if (!manager && /deleted manager/i.test(errorText(err))) {
          setKeyError(errorText(err));
          keyRejected = true;
          return;
        }
        throw err;
      }
    });
    if (ok && !keyRejected && !awaitingConfirmation) {
      await reload();
      if (createdId) onCreated?.(createdId);
      onDone();
    }
  };

  return (
    <form onSubmit={save} className="space-y-3">
      <div className="grid gap-3 sm:grid-cols-2">
        {!manager && (
          <div className="space-y-1 sm:col-span-2">
            <label htmlFor={`${id}-key`} className={LABEL}>Key *</label>
            <Input id={`${id}-key`} value={draft.key} onChange={(e) => set({ key: e.target.value })} spellCheck={false}
                   autoCapitalize="none" className="font-mono" aria-invalid={!!keyError} />
            <p className="text-[11px] text-muted-foreground">
              lowercase letters, digits and -; the id becomes manager-{draft.key || "<key>"}
            </p>
            {keyError && <p role="alert" className="text-xs text-destructive">{keyError}</p>}
          </div>
        )}
        <div className="space-y-1">
          <label htmlFor={`${id}-name`} className={LABEL}>Name *</label>
          <Input id={`${id}-name`} value={draft.name} onChange={(e) => set({ name: e.target.value })} />
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-description`} className={LABEL}>Description</label>
          <Input id={`${id}-description`} value={draft.description} onChange={(e) => set({ description: e.target.value })} />
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-routing-aliases`} className={LABEL}>Routing aliases</label>
          <Input id={`${id}-routing-aliases`} value={draft.routing_aliases}
                 onChange={(e) => set({ routing_aliases: e.target.value })}
                 placeholder="e.g. qa, review" spellCheck={false} autoCapitalize="none" />
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-routing-hint`} className={LABEL}>Routing hint</label>
          <Input id={`${id}-routing-hint`} value={draft.routing_hint}
                 onChange={(e) => set({ routing_hint: e.target.value })}
                 placeholder="What messages should route to this Manager" />
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-routing-mode`} className={LABEL}>Routing mode</label>
          <select id={`${id}-routing-mode`} value={draft.routing_mode} className={SELECT}
                  onChange={(e) => set({ routing_mode: e.target.value as ManagerRoutingMode })}>
            <option value="global">Global (auto-routed)</option>
            <option value="explicit_only">Explicit only (#alias / binding)</option>
            <option value="off">Off</option>
          </select>
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-access-scope`} className={LABEL}>Access scope</label>
          <select id={`${id}-access-scope`} value={draft.access_scope} className={SELECT}
                  onChange={(e) => set({ access_scope: e.target.value as ManagerAccessScope })}>
            <option value="operator_only">Operator only</option>
            <option value="all_admitted">All admitted senders</option>
          </select>
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-default-scope`} className={LABEL}>Default capability scope</label>
          <select id={`${id}-default-scope`} value={draft.default_scope_id ?? ""} className={SELECT}
                  onChange={(e) => set({ default_scope_id: e.target.value || null })}>
            <option value="">Default (chat_only)</option>
            {capabilitySets.map((s) => (
              <option key={s.id} value={s.id}>{s.name} ({s.id})</option>
            ))}
          </select>
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-routing-priority`} className={LABEL}>Routing priority</label>
          <Input id={`${id}-routing-priority`} type="number" min={0} max={1000} value={draft.routing_priority}
                 onChange={(e) => set({ routing_priority: e.target.value })} className="font-mono" />
        </div>
      </div>
      {fixed ? (
        !hideRolesLink && (
          <p className="text-xs text-muted-foreground">
            <a href={settingsHref("roles")} className="underline">Prompt and Agent Profile: Settings → Roles</a>
          </p>
        )
      ) : (
        <>
          <div className="space-y-1">
            <label htmlFor={`${id}-prompt`} className={LABEL}>Responsibility prompt *</label>
            <textarea id={`${id}-prompt`} rows={5} value={draft.system_prompt} className={TEXTAREA}
                      onChange={(e) => set({ system_prompt: e.target.value })} />
          </div>
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-1">
              <label htmlFor={`${id}-profile`} className={LABEL}>Agent Profile</label>
              <select id={`${id}-profile`} value={draft.profile_id ?? ""} className={SELECT}
                      onChange={(e) => set({ profile_id: e.target.value || null })}>
                <option value="">Follow the Manager role</option>
                {profiles.map((p) => <option key={p.profile_id} value={p.profile_id}>{profileLabel(p)}</option>)}
              </select>
            </div>
            <div className="space-y-1">
              <label htmlFor={`${id}-tools`} className={LABEL}>Tools</label>
              <select id={`${id}-tools`} value={draft.tools} className={SELECT} disabled={draft.task_scope === "projects"}
                      onChange={(e) => set({ tools: e.target.value as ManagerTools })}>
                <option value="tasks">Tasks only</option>
                <option value="all">All tools</option>
              </select>
              <p className="text-[11px] text-muted-foreground">
                {draft.tools === "tasks"
                  ? "Tasks only: create tasks, answer about them, and nothing that changes projects, settings or files."
                  : "All tools: also manages projects, schedules and settings, as the default Manager does."}
              </p>
            </div>
            <div className="space-y-1">
              <label htmlFor={`${id}-scope`} className={LABEL}>Task visibility</label>
              <select id={`${id}-scope`} value={draft.task_scope} className={SELECT}
                      onChange={(e) => set({ task_scope: e.target.value as TaskScope,
                        ...(e.target.value === "projects" ? { tools: "tasks" } : {}) })}>
                <option value="own">Own tasks</option>
                <option value="all">Every task</option>
                <option value="projects">Chosen projects</option>
              </select>
              <p className="text-[11px] text-muted-foreground">
                {draft.task_scope === "own"
                  ? "Only the tasks this Manager created: its task tools, overview, spend and task counts see nothing else."
                  : draft.task_scope === "projects"
                    ? "Only the tasks of the chosen projects, whoever created them (also schedules and API clients); it creates tasks only there. Works with Tasks only."
                    : "Every task, also those other Managers created."}
                {" "}A change applies at the next tool call, also on a running Manager.
              </p>
            </div>
            {draft.task_scope === "projects" && (
              <fieldset className="space-y-2 sm:col-span-2">
                <legend className={LABEL}>Projects</legend>
                {manager?.task_scope === "projects" && !manager.scope_project_ids?.length && (
                  <p className="text-xs text-warning">{NO_PROJECTS}</p>
                )}
                {projectsError && <p role="alert" className="text-xs text-destructive">{projectsError}</p>}
                {!projects.length && !projectsError && <p className="text-xs text-muted-foreground">No projects available.</p>}
                {projects.map((project) => (
                  <label key={project.project_id} className="flex min-h-11 items-center gap-2 text-sm">
                    <input type="checkbox" checked={draft.scope_project_ids.includes(project.project_id)}
                           onChange={(e) => set({ scope_project_ids: e.target.checked
                             ? [...draft.scope_project_ids, project.project_id]
                             : draft.scope_project_ids.filter((pid) => pid !== project.project_id) })} />
                    {project.name}
                  </label>
                ))}
              </fieldset>
            )}
            <div className="space-y-1">
              <label htmlFor={`${id}-policy`} className={LABEL}>Task creation</label>
              <select id={`${id}-policy`} value={draft.task_policy} className={SELECT}
                      onChange={(e) => set({ task_policy: e.target.value as TaskPolicy })}>
                <option value="free">Free</option>
                <option value="templates_only">Templates only</option>
              </select>
              <p className="text-[11px] text-muted-foreground">
                {draft.task_policy === "free"
                  ? "Free: any task, with or without a template."
                  : "Templates only: every task comes from one of this Manager's task templates."}
              </p>
            </div>
            <div className="space-y-1">
              <label htmlFor={`${id}-idle`} className={LABEL}>Idle timeout (seconds)</label>
              <Input id={`${id}-idle`} type="number" min={0} max={86400} step={1} required
                     value={draft.idle_timeout_seconds} aria-describedby={`${id}-idle-help`}
                     onChange={(e) => set({ idle_timeout_seconds: e.target.value })} />
              <p id={`${id}-idle-help`} className="text-[11px] text-muted-foreground">
                0 = off; otherwise 60–86400 seconds. Idle processes sleep and resume the same conversation on the next message.
              </p>
            </div>
          </div>
          <label className="flex items-center gap-2 text-sm">
            <Switch checked={draft.enabled} onChange={(enabled) => set({ enabled })} label="Enabled" />
            Enabled
          </label>
        </>
      )}
      {confirmation ? <>
        <p className="text-xs text-warning">{confirmation.impact}</p>
        <FormFooter error={action.error} busy={action.busy} submit="Confirm all tools"
          onCancel={() => setConfirmation(null)} onSubmit={() => void (async () => {
            const pending = confirmation;
            setConfirmation(null);
            if (await action.run(() => confirmManagerUpdate(pending))) {
              await reload();
              onDone();
            }
          })()} />
      </> : <FormFooter error={action.error} busy={action.busy} submit="Save" onCancel={onDone} />}
    </form>
  );
}

// --- Template form ---

interface TemplateDraft {
  key: string;
  name: string;
  description: string;
  project_id: string;
  work_dir: string;
  workspace_mode: "" | "worktree" | "in_place";
  requirement: string;
  planner_instructions: string;
  profiles: { planner: string; worker: string; reviewer: string };
  role_templates: string[];
  inputs: TemplateInput[];
}

type ExampleTemplate = (typeof MANAGER_EXAMPLE.templates)[keyof typeof MANAGER_EXAMPLE.templates];

function templateDraft(key: string, t: TaskTemplate | ExampleTemplate | null): TemplateDraft {
  const full = t as Partial<TaskTemplate> | null;
  return {
    key,
    name: t?.name ?? "",
    description: t?.description ?? "",
    project_id: full?.project_id ?? "",
    work_dir: full?.work_dir ?? "",
    workspace_mode: full?.workspace_mode ?? "",
    requirement: t?.requirement ?? "",
    planner_instructions: t?.planner_instructions ?? "",
    profiles: {
      planner: full?.profiles?.planner ?? "",
      worker: full?.profiles?.worker ?? "",
      reviewer: full?.profiles?.reviewer ?? "",
    },
    role_templates: full?.role_templates ?? [],
    inputs: (t?.inputs ?? []).map((i) => {
      const input = i as Partial<TemplateInput> & { key: string };
      return {
        key: input.key, label: input.label ?? "", kind: input.kind ?? "text",
        required: input.required ?? true, pattern: input.pattern ?? "", hint: input.hint ?? "",
      };
    }),
  };
}

const ROLES = ["planner", "worker", "reviewer"] as const;

export function TemplateForm({
  manager,
  template,
  reload,
  onDone,
}: {
  manager: ManagerInfo;
  template: TaskTemplate | null;
  reload: Reload;
  onDone: () => void;
}) {
  const id = useId();
  const { registry } = useRegistry();
  const [draft, setDraft] = useState<TemplateDraft>(templateDraft(template?.key ?? "", template));
  const [projects, setProjects] = useState<Project[]>([]);
  const [roleOptions, setRoleOptions] = useState<string[]>([]);
  const action = useAction();
  const set = (patch: Partial<TemplateDraft>) => setDraft((d) => ({ ...d, ...patch }));
  const setInput = (index: number, patch: Partial<TemplateInput>) =>
    set({ inputs: draft.inputs.map((input, i) => (i === index ? { ...input, ...patch } : input)) });

  useEffect(() => {
    let alive = true;
    fetchProjects().then((list) => { if (alive) setProjects(list); }).catch(() => {});
    return () => { alive = false; };
  }, []);

  useEffect(() => {
    if (!draft.project_id) {
      setRoleOptions([]);
      return;
    }
    let alive = true;
    fetchRoleTemplates(draft.project_id)
      .then((r) => { if (alive) setRoleOptions(r.templates.map((t) => t.key)); })
      .catch(() => { if (alive) setRoleOptions([]); });
    return () => { alive = false; };
  }, [draft.project_id]);

  const fillExample = (key: string, example: ExampleTemplate) => setDraft(templateDraft(key, example));

  const save = async (e?: React.FormEvent) => {
    e?.preventDefault();
    const profiles: TaskTemplateFields["profiles"] = {};
    for (const role of ROLES) if (draft.profiles[role]) profiles[role] = draft.profiles[role];
    const body: TaskTemplateFields = {
      name: draft.name.trim(),
      description: draft.description.trim(),
      project_id: draft.project_id || null,
      work_dir: draft.work_dir.trim(),
      workspace_mode: draft.workspace_mode || null,
      requirement: draft.requirement,
      planner_instructions: draft.planner_instructions,
      profiles,
      role_templates: draft.project_id ? draft.role_templates : [],
      inputs: draft.inputs,
    };
    const ok = await action.run(() => putManagerTemplate(manager.id, draft.key.trim(), body));
    if (ok) {
      await reload();
      onDone();
    }
  };

  const examples = Object.entries(MANAGER_EXAMPLE.templates);
  return (
    <form onSubmit={save} className="space-y-3">
      {!template && manager.templates.length === 0 && (
        <div className="flex flex-wrap gap-2">
          {examples.map(([key, example]) => (
            <Button key={key} type="button" size="sm" variant="outline" onClick={() => fillExample(key, example)}>
              Start from example: {example.name}
            </Button>
          ))}
        </div>
      )}
      <div className="grid gap-3 sm:grid-cols-2">
        {!template && (
          <div className="space-y-1">
            <label htmlFor={`${id}-key`} className={LABEL}>Key *</label>
            <Input id={`${id}-key`} value={draft.key} onChange={(e) => set({ key: e.target.value })} spellCheck={false}
                   className="font-mono" />
          </div>
        )}
        <div className="space-y-1">
          <label htmlFor={`${id}-name`} className={LABEL}>Name *</label>
          <Input id={`${id}-name`} value={draft.name} onChange={(e) => set({ name: e.target.value })} />
        </div>
        <div className="space-y-1 sm:col-span-2">
          <label htmlFor={`${id}-description`} className={LABEL}>Description</label>
          <Input id={`${id}-description`} value={draft.description} onChange={(e) => set({ description: e.target.value })} />
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-project`} className={LABEL}>Project</label>
          <select id={`${id}-project`} value={draft.project_id} className={SELECT}
                  onChange={(e) => set({ project_id: e.target.value, role_templates: [] })}>
            <option value="">Any project</option>
            {projects.map((p) => <option key={p.project_id} value={p.project_id}>{p.name}</option>)}
          </select>
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-workdir`} className={LABEL}>Work directory</label>
          <Input id={`${id}-workdir`} value={draft.work_dir} onChange={(e) => set({ work_dir: e.target.value })}
                 spellCheck={false} className="font-mono" />
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-mode`} className={LABEL}>Run mode</label>
          <select id={`${id}-mode`} value={draft.workspace_mode} className={SELECT}
                  onChange={(e) => set({ workspace_mode: e.target.value as TemplateDraft["workspace_mode"] })}>
            <option value="">Default</option>
            <option value="worktree">Worktree</option>
            <option value="in_place">In place</option>
          </select>
        </div>
      </div>
      <div className="space-y-1">
        <label htmlFor={`${id}-requirement`} className={LABEL}>Requirement *</label>
        <textarea id={`${id}-requirement`} rows={3} value={draft.requirement} className={TEXTAREA}
                  onChange={(e) => set({ requirement: e.target.value })} />
        <p className="text-[11px] text-muted-foreground">Use {"{{input_key}}"} for an input</p>
      </div>
      <div className="space-y-1">
        <label htmlFor={`${id}-instructions`} className={LABEL}>Planner instructions</label>
        <textarea id={`${id}-instructions`} rows={3} value={draft.planner_instructions} className={TEXTAREA}
                  onChange={(e) => set({ planner_instructions: e.target.value })} />
      </div>
      <div className="grid gap-3 sm:grid-cols-3">
        {ROLES.map((role) => (
          <div key={role} className="space-y-1">
            <label htmlFor={`${id}-profile-${role}`} className={LABEL}>
              {role[0].toUpperCase() + role.slice(1)} Agent Profile
            </label>
            <select id={`${id}-profile-${role}`} value={draft.profiles[role]} className={SELECT}
                    onChange={(e) => set({ profiles: { ...draft.profiles, [role]: e.target.value } })}>
              <option value="">Settings</option>
              {(registry?.profiles ?? []).filter((p) => p.roles.includes(role)).map((p) => (
                <option key={p.profile_id} value={p.profile_id}>{profileLabel(p)}</option>
              ))}
            </select>
          </div>
        ))}
      </div>
      <div className="space-y-1">
        <label htmlFor={`${id}-roletemplates`} className={LABEL}>Role templates</label>
        <select id={`${id}-roletemplates`} multiple value={draft.role_templates} className={`${SELECT} h-24`}
                disabled={!draft.project_id}
                onChange={(e) => set({ role_templates: Array.from(e.target.selectedOptions, (o) => o.value) })}>
          {roleOptions.map((key) => <option key={key} value={key}>{key}</option>)}
        </select>
        {!draft.project_id && <p className="text-[11px] text-muted-foreground">Choose a project first.</p>}
      </div>
      <div className="space-y-2">
        <div className="flex items-center gap-2">
          <span className={LABEL}>Inputs</span>
          <Button type="button" size="sm" variant="outline" disabled={draft.inputs.length >= MAX_INPUTS}
                  onClick={() => set({ inputs: [...draft.inputs, { key: "", label: "", kind: "text", required: true, pattern: "", hint: "" }] })}>
            <Plus className="h-3.5 w-3.5" /> Add input
          </Button>
        </div>
        {draft.inputs.map((input, index) => (
          <div key={index} role="group" aria-label={`Input ${index + 1}`}
               className="grid items-center gap-2 sm:grid-cols-[1fr_1fr_6rem_auto_1fr_1fr_auto]">
            <Input aria-label="Input key" placeholder="key" value={input.key} className="font-mono"
                   onChange={(e) => setInput(index, { key: e.target.value })} />
            <Input aria-label="Input label" placeholder="label" value={input.label}
                   onChange={(e) => setInput(index, { label: e.target.value })} />
            <select aria-label="Input kind" value={input.kind} className={SELECT}
                    onChange={(e) => setInput(index, { kind: e.target.value as TemplateInput["kind"] })}>
              <option value="text">text</option>
              <option value="url">url</option>
            </select>
            <label className="flex items-center gap-1 text-xs">
              <input type="checkbox" aria-label="Input required" checked={input.required}
                     onChange={(e) => setInput(index, { required: e.target.checked })} />
              required
            </label>
            <Input aria-label="Input pattern" placeholder="pattern" value={input.pattern} className="font-mono"
                   onChange={(e) => setInput(index, { pattern: e.target.value })} />
            <Input aria-label="Input hint" placeholder="hint" value={input.hint}
                   onChange={(e) => setInput(index, { hint: e.target.value })} />
            <Button type="button" variant="ghost" size="sm" aria-label={`Remove input ${index + 1}`}
                    onClick={() => set({ inputs: draft.inputs.filter((_, i) => i !== index) })}>
              <Trash2 className="h-3.5 w-3.5" />
            </Button>
          </div>
        ))}
      </div>
      <FormFooter error={action.error} busy={action.busy} submit="Save template" onCancel={onDone} />
    </form>
  );
}

export function TemplateRow({ manager, template, reload }: { manager: ManagerInfo; template: TaskTemplate; reload: Reload }) {
  const [editing, setEditing] = useState(false);
  const action = useAction();
  const remove = () => {
    if (confirm(`Delete template ${template.name}?`)) {
      action.run(async () => {
        await deleteManagerTemplate(manager.id, template.key);
        await reload();
      });
    }
  };
  const project = template.project_id;
  return (
    <Row
      title={<RowName name={template.name} builtin={false} kind={template.key} />}
      actions={
        <EditDelete what="template" name={template.name} editing={editing} busy={action.busy}
                    onEdit={() => setEditing(!editing)} onDelete={remove} />
      }
      below={
        <>
          {action.error && <p role="alert" className="text-xs text-destructive">{action.error}</p>}
          {editing && (
            <div className={EDIT_BOX}>
              <TemplateForm manager={manager} template={template} reload={reload} onDone={() => setEditing(false)} />
            </div>
          )}
        </>
      }
    >
      <p className="text-xs text-muted-foreground">
        {project ? <ProjectName id={project} /> : "any project"} · {template.inputs.length}{" "}
        {template.inputs.length === 1 ? "input" : "inputs"}
      </p>
    </Row>
  );
}

function ProjectName({ id }: { id: string }) {
  const [name, setName] = useState(id);
  useEffect(() => {
    let alive = true;
    fetchProjects().then((list) => {
      const found = list.find((p) => p.project_id === id);
      if (alive && found) setName(found.name);
    }).catch(() => {});
    return () => { alive = false; };
  }, [id]);
  return <>{name}</>;
}

// --- The list ---

function ManagerRow({ manager, managers, bindings, snapshot, reload }: {
  manager: ManagerInfo; managers: ManagerInfo[]; bindings: Binding[];
  snapshot: Omit<ReturnType<typeof useManagerChatBindings>, "bindings">; reload: Reload;
}) {
  const [editing, setEditing] = useState(false);
  const action = useAction();
  const remove = () => {
    if (confirm(`Delete ${manager.name}? Its conversations stay stored but are no longer listed under any Manager, and its key cannot be used again.`)) {
      action.run(async () => {
        await deleteManager(manager.id);
        await reload();
      });
    }
  };
  const pending = manager.state.sync === "pending";
  const allTools = manager.builtin || manager.tools === "all";
  return (
    <Row
      title={
        <>
          <RowName name={manager.name} builtin={manager.builtin} />
          <Badge variant="outline">{allTools ? "all tools" : "tasks only"}</Badge>
          {manager.task_scope === "projects" ? (
            manager.scope_project_ids.length
              ? <Badge variant="outline"><span>projects: {manager.scope_project_ids.map((pid, i) => (
                  <span key={pid}>{i > 0 ? ", " : ""}<ProjectName id={pid} /></span>
                ))}</span></Badge>
              : <Badge variant="warning" title={NO_PROJECTS}>no projects</Badge>
          ) : <Badge variant="outline">{manager.builtin || manager.task_scope === "all" ? "every task" : "own tasks"}</Badge>}
          {manager.task_policy === "templates_only" && <Badge variant="outline">templates only</Badge>}
          {pending && (
            <Badge variant="warning" title={manager.state.sync_error}>Not in force yet</Badge>
          )}
          {!manager.enabled && <Badge variant="outline">Off</Badge>}
        </>
      }
      actions={
        manager.builtin ? (
          <Button type="button" variant="ghost" size="sm" onClick={() => setEditing(!editing)} aria-expanded={editing}
                  aria-label={`Edit Manager ${manager.name}`}>
            Edit
          </Button>
        ) : (
          <EditDelete what="Manager" name={manager.name} editing={editing} busy={action.busy}
                      onEdit={() => setEditing(!editing)} onDelete={remove} />
        )
      }
      below={
        <>
          {action.error && <p role="alert" className="text-xs text-destructive">{action.error}</p>}
          {editing && (
            <div className={EDIT_BOX}>
              <ManagerForm manager={manager} reload={reload} onDone={() => setEditing(false)} />
            </div>
          )}
          {!manager.builtin && (
            <RegistryList
              title="Task templates"
              hint="What this Manager's tasks run with."
              addLabel="Add template"
              form={(close) => <TemplateForm manager={manager} template={null} reload={reload} onDone={close} />}
            >
              {manager.templates.map((t) => <TemplateRow key={t.key} manager={manager} template={t} reload={reload} />)}
            </RegistryList>
          )}
          <ManagerChatBindings manager={manager} managers={managers} bindings={bindings} snapshot={snapshot} reload={reload} />
          {!manager.builtin && <ManagerSessions managerId={manager.id} />}
          <ManagerInstalls manager={manager} hasScenarios={managers.some((item) => !item.builtin)} />
          <PromptDietWizard
            managerId={manager.id}
            managerName={manager.name}
            systemPrompt={manager.system_prompt}
            onApplied={reload}
          />
          <DigitalEmployeeStudio managerId={manager.id} managerName={manager.name} />
        </>
      }
    >
      {manager.description && <p className="break-words text-xs text-muted-foreground">{manager.description}</p>}
      {pending && (
        <p className="text-xs text-warning">
          Not in force yet{manager.state.sync_error ? `: ${manager.state.sync_error}` : ""}; retrying
        </p>
      )}
      <p className="text-xs text-muted-foreground">
        {manager.templates.length} {manager.templates.length === 1 ? "template" : "templates"} · today{" "}
        {formatUsd(manager.spend.today_usd)}
      </p>
    </Row>
  );
}

/** Settings → Managers: each Manager's duty, tools, task visibility and task templates. */
export function ManagersSection() {
  const [managers, setManagers] = useState<ManagerInfo[] | null>(null);
  const [error, setError] = useState("");
  const [example, setExample] = useState(0);
  const snapshot = useManagerChatBindings();
  const { bindings: chatBindings, ...chatState } = snapshot;
  const { refresh: refreshChats } = chatState;
  const managerVersion = useRef(0);
  const load = useCallback(async () => {
    const version = ++managerVersion.current;
    const definitions = fetchManagers().then((list) => {
      if (version === managerVersion.current) { setManagers(list); setError(""); }
    }).catch((err: unknown) => {
      if (version === managerVersion.current) setError(errorText(err));
    });
    await Promise.all([definitions, refreshChats()]);
  }, [refreshChats]);

  useEffect(() => {
    void load();
    return () => { managerVersion.current++; };
  }, [load]);

  const anyPending = !!managers?.some((m) => m.state.sync === "pending");
  useEffect(() => {
    if (!anyPending) return;
    return startRealtimeTopic(["system.changed"], () => load(), {
      immediate: false,
      fallbackPollMs: POLL_MS,
    });
  }, [anyPending, load]);

  if (!managers) {
    return error ? (
      <div className="space-y-3">
        <p role="alert" className="break-words text-sm text-destructive">{error}</p>
        <Button variant="outline" onClick={() => void load()}>Retry</Button>
      </div>
    ) : (
      <div className="flex h-32 items-center justify-center">
        <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" aria-label="Loading" />
      </div>
    );
  }
  const grouped = new Map<string, Binding[]>();
  for (const binding of chatBindings ?? []) {
    const group = grouped.get(binding.manager_id) ?? [];
    group.push(binding);
    grouped.set(binding.manager_id, group);
  }
  const hasScenarios = managers.some((m) => !m.builtin);
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-2">
        <Button size="sm" variant="outline" disabled={snapshot.busy} onClick={() => void snapshot.refresh()}>
          {snapshot.error ? "Retry chats" : "Refresh chats"}
        </Button>
        {snapshot.loading && <span role="status" className="text-xs text-muted-foreground">Loading chats…</span>}
        {snapshot.error && <p role="alert" className="break-words text-xs text-destructive">{snapshot.error}</p>}
      </div>
      {hasScenarios && <ManagerConsolidationPanel reload={load} />}
      <RegistryList
        title="Managers"
        hint="Each Manager has its own prompt, tools and task visibility."
        addLabel="Add Manager"
        form={(close) => <ManagerForm manager={null} reload={load} onDone={close} />}
      >
        {managers.map((m) => <ManagerRow key={m.id} manager={m} managers={managers}
          bindings={grouped.get(m.id) ?? []} snapshot={chatState} reload={load} />)}
      </RegistryList>
      <ExampleManager reload={load} key={`example-${example}`} onDone={() => setExample((n) => n + 1)} />
      <ManagerCleanup />
      {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
    </div>
  );
}

interface ConsolidationPreviewResult {
  dry_run: boolean;
  applied: boolean;
  target_manager_id: string;
  sources_to_consolidate: {
    manager_id: string;
    name: string;
    routing_mode: string;
    enabled: boolean;
    already_retired: boolean;
  }[];
  skipped_sources: {
    manager_id: string;
    name: string;
    routing_mode: string;
    enabled: boolean;
    reason: "explicit_only" | "disabled" | "not_selected";
  }[];
  playbooks_to_upsert: {
    source_manager_id: string;
    slug: string;
    title: string;
    trigger_keywords: string[];
    sop_markdown: string;
    action: "create" | "update" | "unchanged";
  }[];
  templates_to_migrate: {
    source_manager_id: string;
    source_key: string;
    target_key: string;
    name: string;
    action: "create" | "update" | "unchanged";
  }[];
  routing_updates: {
    kind: "routing_rule" | "chat_binding" | "chat_binding_pool";
    ref: string;
    source_manager_id: string;
    target_manager_id: string;
    detail: string;
  }[];
  trigger_updates: {
    binding_id: string;
    trigger_kind: string;
    trigger_id: string;
    source_manager_id: string;
    target_manager_id: string;
  }[];
  ledger_items_to_merge: {
    item_id: string;
    number: number;
    title: string;
    bucket: "open" | "blocked" | "waiting_external";
    source_manager_id: string;
    target_scope: string;
  }[];
  aliases_to_add: string[];
  aliases_overflow: string[];
  rename_default: {
    from: string;
    to: string;
    will_rename: boolean;
    skipped_reason: string | null;
  } | null;
  retired_manager_ids: string[];
}

function skipReasonLabel(reason: string): string {
  if (reason === "explicit_only") return "仅显式调用 (explicit_only)";
  if (reason === "disabled") return "已停用";
  return "未选中";
}

export function ManagerConsolidationPanel({ reload }: { reload: Reload }) {
  const id = useId();
  const [includeExplicitOnly, setIncludeExplicitOnly] = useState(false);
  const [busy, setBusy] = useState<"preview" | "apply" | null>(null);
  const [error, setError] = useState("");
  const [result, setResult] = useState<ConsolidationPreviewResult | null>(null);

  const runConsolidation = async (dryRun: boolean) => {
    if (busy) return;
    setBusy(dryRun ? "preview" : "apply");
    setError("");
    try {
      const response = await callV1<ConsolidationPreviewResult>(
        "/api/v1/digital_employees/consolidate_managers",
        {
          dry_run: dryRun,
          include_explicit_only: includeExplicitOnly,
        },
      );
      if ("status" in response) {
        throw new V1Error(202, "unavailable", response.impact);
      }
      setResult(response);
      if (!dryRun) {
        await reload();
      }
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(null);
    }
  };

  const hasChanges = Boolean(
    result && (
      result.sources_to_consolidate.length > 0
      || result.rename_default?.will_rename
    ),
  );

  return (
    <Card data-manager-consolidation="">
      <CardHeader className="pb-2">
        <CardTitle className="text-sm font-semibold">归并至默认 Bot（秘书）</CardTitle>
      </CardHeader>
      <CardContent className="space-y-3 text-sm">
        <p className="text-xs text-muted-foreground">
          将现有领域 Bot 的职责 Prompt、任务模板、路由规则、群聊绑定、触发器与活跃工作账本平滑收拢至默认 Bot，并将原实例设为停用（不删除任何历史对话与任务）。
        </p>
        <div className="flex flex-wrap items-center gap-3">
          <label htmlFor={`${id}-include-explicit`} className="flex min-h-8 items-center gap-2 text-xs">
            <input
              id={`${id}-include-explicit`}
              type="checkbox"
              checked={includeExplicitOnly}
              disabled={busy !== null}
              onChange={(event) => {
                setIncludeExplicitOnly(event.target.checked);
                setResult(null);
                setError("");
              }}
            />
            同时归并仅显式调用 (explicit_only) 实例
          </label>
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={busy !== null}
            onClick={() => void runConsolidation(true)}
          >
            {busy === "preview" ? "正在生成预览…" : "预览归并方案"}
          </Button>
          {result?.dry_run && (
            <Button
              type="button"
              size="sm"
              disabled={busy !== null || !hasChanges}
              onClick={() => void runConsolidation(false)}
            >
              {busy === "apply" ? "正在执行归并…" : "确认执行归并"}
            </Button>
          )}
        </div>

        {error && <p role="alert" className="break-words text-xs text-destructive">{error}</p>}

        {result && (
          <div className="space-y-2 rounded-md border border-border bg-muted/30 p-3 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span role="status" className="font-medium text-foreground">
                {result.dry_run ? "归并预览（未写入）" : "归并已完成"}
              </span>
              <Badge variant={result.dry_run ? "outline" : "default"}>
                {result.dry_run ? "Dry-Run" : "已应用"}
              </Badge>
            </div>

            <dl className="grid grid-cols-2 gap-2 sm:grid-cols-3">
              <div className="flex justify-between gap-2 rounded bg-background/60 px-2 py-1">
                <dt className="text-muted-foreground">待归并实例</dt>
                <dd className="font-mono">{result.sources_to_consolidate.length}</dd>
              </div>
              <div className="flex justify-between gap-2 rounded bg-background/60 px-2 py-1">
                <dt className="text-muted-foreground">跳过实例</dt>
                <dd className="font-mono">{result.skipped_sources.length}</dd>
              </div>
              <div className="flex justify-between gap-2 rounded bg-background/60 px-2 py-1">
                <dt className="text-muted-foreground">Playbooks</dt>
                <dd className="font-mono">{result.playbooks_to_upsert.length}</dd>
              </div>
              <div className="flex justify-between gap-2 rounded bg-background/60 px-2 py-1">
                <dt className="text-muted-foreground">任务模板</dt>
                <dd className="font-mono">{result.templates_to_migrate.length}</dd>
              </div>
              <div className="flex justify-between gap-2 rounded bg-background/60 px-2 py-1">
                <dt className="text-muted-foreground">路由与绑定</dt>
                <dd className="font-mono">{result.routing_updates.length}</dd>
              </div>
              <div className="flex justify-between gap-2 rounded bg-background/60 px-2 py-1">
                <dt className="text-muted-foreground">触发器 / 账本</dt>
                <dd className="font-mono">
                  {result.trigger_updates.length} / {result.ledger_items_to_merge.length}
                </dd>
              </div>
            </dl>

            {result.sources_to_consolidate.length > 0 && (
              <div className="space-y-1">
                <p className="font-medium text-foreground">
                  {result.dry_run ? "将归并的场景实例" : "已归并的场景实例"}：
                </p>
                <ul className="list-inside list-disc space-y-0.5 text-muted-foreground">
                  {result.sources_to_consolidate.map((src) => (
                    <li key={src.manager_id}>
                      {src.name} (<span className="font-mono">{src.manager_id}</span>)
                      {src.already_retired ? " · 已停用" : ""}
                    </li>
                  ))}
                </ul>
              </div>
            )}

            {result.skipped_sources.length > 0 && (
              <div className="space-y-1">
                <p className="font-medium text-foreground">保留未归并的实例：</p>
                <ul className="list-inside list-disc space-y-0.5 text-muted-foreground">
                  {result.skipped_sources.map((src) => (
                    <li key={src.manager_id}>
                      {src.name} (<span className="font-mono">{src.manager_id}</span>) · {skipReasonLabel(src.reason)}
                    </li>
                  ))}
                </ul>
              </div>
            )}

            {result.aliases_to_add.length > 0 && (
              <p className="text-muted-foreground">
                合并路由别名：<span className="font-mono">{result.aliases_to_add.join(", ")}</span>
                {result.aliases_overflow.length > 0 && (
                  <span>（超出上限未合并：{result.aliases_overflow.join(", ")}）</span>
                )}
              </p>
            )}

            {result.rename_default && (
              <p className="text-muted-foreground">
                默认 Bot 名称：{result.rename_default.from || "（空）"} → {result.rename_default.to}
                {!result.rename_default.will_rename && result.rename_default.skipped_reason
                  ? `（已跳过：${result.rename_default.skipped_reason}）`
                  : ""}
              </p>
            )}

            {result.dry_run && !hasChanges && (
              <p className="text-muted-foreground">
                当前无可归并的场景实例。如需一并归并仅显式调用实例，请勾选上方选项后重新预览。
              </p>
            )}
          </div>
        )}
      </CardContent>
    </Card>
  );
}

/** "New from example": the create form filled from the GitHub example; nothing is saved until Save. */
export function ExampleManager({ reload, onDone }: { reload: Reload; onDone: () => void }) {
  const [open, setOpen] = useState(false);
  return (
    <div>
      <Button type="button" size="sm" variant="outline" onClick={() => setOpen(!open)} aria-expanded={open}>
        <Plus className="h-3.5 w-3.5" /> New from example
      </Button>
      {open && (
        <div className={EDIT_BOX}>
          <ManagerForm manager={null} initial={exampleDraft()} reload={reload} onDone={() => { setOpen(false); onDone(); }} />
        </div>
      )}
    </div>
  );
}
