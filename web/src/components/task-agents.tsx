import { useId, useState } from "react";
import { Bot, CheckCircle2, Loader2 } from "lucide-react";
import { AgentProfileSelect } from "@/components/agent-profiles";
import { SELECT } from "@/components/registry-ui";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  setTaskAdvisorProfile,
  setTaskAgents,
  type EffectiveProfile,
  type SettingSource,
  type Sourced,
  type TaskAdvisorCompatibleProfile,
  type TaskAdvisorView,
  type TaskAgents,
  type TaskAgentsUpdate,
  type TaskLimitRole,
  type TaskRole,
  type SystemPromptMode,
  type TaskRoleConcurrency,
} from "@/lib/api";
import { roleLabel } from "@/lib/runtime-catalog";
import { AGENT_PROFILE } from "@/lib/settings-pages";
import { profileLabel, profileName, useRegistry } from "@/lib/use-registry";
import { cn } from "@/lib/utils";

/** Where a role's Agent Profile comes from, in words (as the settings layers name themselves). */
const PROFILE_SOURCES: Partial<Record<SettingSource, string>> = {
  builtin: "built-in default",
  system: "the shared defaults (Settings → Roles)",
  role: "the role (Settings → Roles)",
  project: "this project",
  role_project: "this role in the project",
};

/** Where a Worker's or Reviewer's limit in the task comes from, in words: its own, else the default. */
const LIMIT_SOURCES: Partial<Record<SettingSource, string>> = {
  task: "this task",
  role: "Settings → Roles default",
  builtin: "built-in default",
};

const limitText = (limit: TaskRoleConcurrency) => LIMIT_SOURCES[limit.source] ?? limit.source;

/** A role's Agent Profile chosen in the task rather than by a settings layer: by the user, or by its Planner. */
const CHOSEN: Partial<Record<SettingSource, string>> = {
  task: "chosen for this task",
  planner_task: "chosen by the Planner for the rest of the task",
  planner_step: "chosen by the Planner for this step",
};

const profileText = (profile: Sourced<EffectiveProfile>) =>
  CHOSEN[profile.source] ?? `from ${PROFILE_SOURCES[profile.source] ?? profile.source}`;

/** A number field's value as the API takes it: "" is null; a value that does not parse goes as typed. */
function numberOrTyped(text: string) {
  const number = Number(text);
  return text === "" ? null : Number.isFinite(number) ? number : text;
}

const LIMIT_LABELS: Record<TaskLimitRole, string> = {
  worker: "Workers at once in this task",
  reviewer: "Reviewers at once in this task",
};
const ROLES: TaskRole[] = ["planner", "worker", "reviewer"];
const LABEL = "block text-xs font-medium text-muted-foreground";
const LINK =
  "text-primary underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

function Now({ id, children }: { id?: string; children: React.ReactNode }) {
  return (
    <p id={id} aria-live="polite" className="text-xs text-muted-foreground">
      Now: {children}
    </p>
  );
}

const Value = ({ children }: { children: React.ReactNode }) => (
  <span className="font-mono text-sm font-medium text-foreground">{children}</span>
);

/** Save one change of the task's agents; `error` holds the server's reason when it refuses. */
function useSave(taskId: string, onSaved: (agents: TaskAgents) => void) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const save = async (changes: TaskAgentsUpdate) => {
    setBusy(true);
    setError("");
    try {
      const saved = await setTaskAgents(taskId, changes);
      onSaved(saved.agents);
      return saved;
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      return null;
    } finally {
      setBusy(false);
    }
  };
  return { busy, error, save };
}

function ErrorLine({ id, error }: { id: string; error: string }) {
  return error ? (
    <p id={id} role="alert" className="text-xs text-destructive">
      {error}
    </p>
  ) : null;
}

/** The role's Agent Profile: what runs it and where that comes from; a task that has not completed chooses its own. */
function ProfileField({
  taskId,
  role,
  profile,
  editable,
  onSaved,
}: {
  taskId: string;
  role: TaskRole;
  profile: Sourced<EffectiveProfile>;
  editable: boolean;
  onSaved: (agents: TaskAgents) => void;
}) {
  const id = useId();
  const { registry } = useRegistry();
  const registered = registry?.profiles.find((item) => item.profile_id === profile.value.profile_id);
  const label = registered ? profileLabel(registered) : profileName(profile.value);
  const own = profile.source === "task" ? profile.value.profile_id : "";
  // The choice being saved, shown until the answer.
  const [pending, setPending] = useState<string | null>(null);
  const [note, setNote] = useState("");
  const { busy, error, save } = useSave(taskId, onSaved);

  const choose = async (profileId: string) => {
    if (profileId === own) return;
    setPending(profileId);
    setNote("");
    const saved = await save({ profiles: { [role]: profileId || null } });
    setPending(null);
    if (saved?.note) setNote(saved.note);
  };

  const now = (
    <Now id={`${id}-now`}>
      <Value>{label}</Value> · {profileText(profile)}
    </Now>
  );
  if (!editable) {
    return (
      <div className="space-y-1">
        <p className={LABEL}>{AGENT_PROFILE.name}</p>
        {now}
      </div>
    );
  }
  return (
    <div className="min-w-0 space-y-1">
      <label htmlFor={`${id}-profile`} className={LABEL}>
        {AGENT_PROFILE.name}
      </label>
      {now}
      {/* A disabled fieldset disables the picker while a choice saves. */}
      <fieldset disabled={busy} className="min-w-0">
        <AgentProfileSelect
          id={`${id}-profile`}
          value={pending ?? own}
          onChange={choose}
          emptyLabel={
            own
              ? "From settings"
              : `${profile.source === "planner_task" ? "The Planner's choice" : "From settings"}: ${label}`
          }
          roles={[role]}
          describedBy={`${id}-now${error ? ` ${id}-error` : ""}`}
          unlistedName={own ? label : undefined}
          className={cn(SELECT, "h-11 sm:h-9")}
        />
      </fieldset>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        {busy && <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" aria-label="Saving" />}
        {own && !busy && (
          <button type="button" onClick={() => choose("")} className={cn("min-h-11 text-xs sm:min-h-0", LINK)}>
            Clear the task's choice
          </button>
        )}
      </div>
      <ErrorLine id={`${id}-error`} error={error} />
      {note && !error && (
        <p role="status" className="flex items-start gap-1 text-xs text-success">
          <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          <span>Saved: {note}.</span>
        </p>
      )}
    </div>
  );
}

/** The role's system prompt mode for any runtime, which the task may set for itself. */
function PromptModeField({
  taskId,
  role,
  mode,
  editable,
  onSaved,
}: {
  taskId: string;
  role: TaskRole;
  mode: Sourced<SystemPromptMode>;
  editable: boolean;
  onSaved: (agents: TaskAgents) => void;
}) {
  const id = useId();
  const { busy, error, save } = useSave(taskId, onSaved);
  const own = mode.source === "task";
  const label = mode.value === "replace" ? "Replace the runtime's prompt" : "Append to the runtime's prompt";
  if (!editable) {
    return (
      <div className="space-y-1">
        <p className={LABEL}>System prompt</p>
        <Now id={`${id}-now`}>
          <Value>{label}</Value>
        </Now>
      </div>
    );
  }
  return (
    <div className="min-w-0 space-y-1">
      <label htmlFor={`${id}-mode`} className={LABEL}>
        System prompt
      </label>
      <select
        id={`${id}-mode`}
        value={mode.value}
        disabled={busy}
        onChange={(e) => save({ system_prompt_modes: { [role]: e.target.value as SystemPromptMode } })}
        aria-describedby={error ? `${id}-error` : undefined}
        className={cn(SELECT, "h-11 sm:h-9")}
      >
        <option value="append">Append to the runtime&apos;s prompt</option>
        <option value="replace">Replace the runtime&apos;s prompt</option>
      </select>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        {busy && <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" aria-label="Saving" />}
        {own && !busy && (
          <button
            type="button"
            onClick={() => save({ system_prompt_modes: { [role]: null } })}
            className={cn("min-h-11 text-xs sm:min-h-0", LINK)}
          >
            task setting · reset
          </button>
        )}
      </div>
      <ErrorLine id={`${id}-error`} error={error} />
    </div>
  );
}

/** A Worker's or Reviewer's limit in the task: what applies and why; a task that has not completed sets its own. */
function LimitField({
  taskId,
  role,
  limit,
  editable,
  hintId,
  onSaved,
}: {
  taskId: string;
  role: TaskLimitRole;
  limit: TaskRoleConcurrency;
  editable: boolean;
  hintId: string;
  onSaved: (agents: TaskAgents) => void;
}) {
  const id = useId();
  const own = limit.task == null ? "" : String(limit.task);
  // null: untouched, the field shows the task's own limit as saved.
  const [draft, setDraft] = useState<string | null>(null);
  const { busy, error, save } = useSave(taskId, onSaved);
  const text = draft ?? own;
  const changed = text.trim() !== own;

  const submit = async (value: number | string | null) => {
    if (await save({ concurrency: { [role]: value } })) setDraft(null);
  };

  const now = (
    <Now id={`${id}-now`}>
      <Value>{limit.value}</Value> · {limitText(limit)}
    </Now>
  );
  if (!editable) {
    return (
      <div className="space-y-1">
        <p className={LABEL}>{LIMIT_LABELS[role]}</p>
        {now}
      </div>
    );
  }
  return (
    <form
      className="space-y-1"
      onSubmit={(e) => {
        e.preventDefault();
        if (changed && !busy) submit(numberOrTyped(text.trim()));
      }}
    >
      <label htmlFor={`${id}-input`} className={LABEL}>
        {LIMIT_LABELS[role]}
      </label>
      {now}
      <div className="flex flex-wrap items-center gap-2">
        <Input
          id={`${id}-input`}
          inputMode="numeric"
          value={text}
          onChange={(e) => setDraft(e.target.value)}
          placeholder={`Default: ${limit.default.value}`}
          aria-invalid={!!error}
          aria-describedby={`${id}-now ${hintId}${error ? ` ${id}-error` : ""}`}
          className="h-11 w-36 sm:h-9"
        />
        <Button type="submit" size="sm" disabled={!changed || busy} className="h-11 sm:h-8">
          {busy && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
          Save
        </Button>
        {limit.task != null && (
          <Button type="button" variant="outline" size="sm" disabled={busy} onClick={() => submit(null)} className="h-11 sm:h-8">
            Clear
          </Button>
        )}
      </div>
      <ErrorLine id={`${id}-error`} error={error} />
    </form>
  );
}

const ADVISOR_REASON_LABELS: Record<string, string> = {
  runtime_lacks_no_tools: "no-tools unsupported / 不支持无工具模式",
  gateway_translated: "gateway translated / 不支持网关翻译",
  runtime_excludes_role: "role unsupported / 运行时不支持该角色",
  runtime_cannot_replace_prompt: "prompt replace unsupported / 不支持替换系统提示",
  price_blocks_cap: "missing price / 缺少完整价格",
  provider_disabled: "provider disabled / Provider 已停用",
  api_key_missing: "API key missing / 缺少 API Key",
  binding_invalid: "invalid binding / 绑定配置无效",
  unknown_profile: "profile missing / Profile 不存在",
};

const ADVISOR_CODE_LABELS: Record<string, string> = {
  not_chosen: "Planner did not choose (not_chosen) / 规划者未选定",
  incompatible: "Planner choice incompatible (incompatible) / 规划者所选不兼容",
  declined: "Planner declined (declined) / 规划者已停用",
};

const ADVISOR_DEFAULT_SOURCE_LABELS: Record<string, string> = {
  project: "project default / 项目缺省",
  role: "role setting (Settings → Roles) / 角色设置",
  builtin: "built-in default / 内置默认",
};

function advisorOptionLabel(item: TaskAdvisorCompatibleProfile): string {
  const name = item.name || item.profile_id;
  if (item.compatible || item.reasons.length === 0) return name;
  return `${name} (incompatible: ${item.reasons.map((r) => ADVISOR_REASON_LABELS[r] ?? r).join(", ")})`;
}

function advisorSourceLabel(advisor: TaskAdvisorView): string {
  if (advisor.legacy) {
    const layer = advisor.source === "role" ? "role setting / 角色设置" : "built-in default / 内置默认";
    return `${layer} · pre-upgrade task / 升级前任务`;
  }
  switch (advisor.state) {
    case "pending":
      return "Waiting for Planner initialization / 等待规划者初始化";
    case "planner":
      return "Planner initialized / 规划者初始化";
    case "user":
      return "User setting / 用户设置";
    case "off":
      return `Not enabled / 未启用 · ${ADVISOR_CODE_LABELS[advisor.code ?? ""] ?? advisor.code ?? "off"}`;
    case "defaulted": {
      const layer = ADVISOR_DEFAULT_SOURCE_LABELS[advisor.default_source ?? "builtin"] ?? advisor.default_source ?? "default";
      const code = ADVISOR_CODE_LABELS[advisor.code ?? ""] ?? advisor.code ?? "not_chosen";
      return `${code} · using ${layer}`;
    }
    default:
      return advisor.source ?? "";
  }
}

/** Task-layer Advisor & Advice Check configuration (shown only when the project has advisor enabled). */
function TaskAdvisorRow({
  taskId,
  advisor,
  editable,
  onSaved,
}: {
  taskId: string;
  advisor: TaskAdvisorView;
  editable: boolean;
  onSaved: (agents: TaskAgents) => void;
}) {
  const id = useId();
  const [busyRole, setBusyRole] = useState<"advisor" | "advice_check" | null>(null);
  const [error, setError] = useState("");
  const [savedMsg, setSavedMsg] = useState("");

  const saveAdvisor = async (role: "advisor" | "advice_check", profileId: string | null) => {
    setBusyRole(role);
    setError("");
    setSavedMsg("");
    try {
      const res = await setTaskAdvisorProfile(taskId, { role, profile_id: profileId });
      onSaved(res.agents);
      setSavedMsg(role === "advisor" ? "Advisor profile updated / 顾问配置已保存。" : "Advice check profile updated / 建议核验配置已保存。");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyRole(null);
    }
  };

  const advisorSelected = advisor.state === "user" && advisor.profile ? advisor.profile.profile_id : "";
  const advisorProfileText = advisor.profile ? profileName(advisor.profile) : null;
  const judge = advisor.advice_check;
  const judgeSelected = judge.override_profile_id ?? "";
  const judgeProfileText = judge.profile ? profileName(judge.profile) : "—";
  const judgeSourceText =
    judge.source === "user"
      ? "User setting / 用户设置"
      : judge.source === "role"
        ? "Role setting (Settings → Roles) / 角色设置"
        : "Built-in default / 内置默认";

  return (
    <div data-task-advisor-row="true" className="space-y-2 px-4 py-3">
      <h4 className="text-sm font-medium">Advisor · 顾问</h4>
      <div className="grid gap-4 sm:grid-cols-2">
        <div className="min-w-0 space-y-1">
          <label htmlFor={`${id}-advisor`} className={LABEL}>
            Advisor {AGENT_PROFILE.name} · 顾问模型
          </label>
          <Now id={`${id}-advisor-now`}>
            {advisorProfileText ? <><Value>{advisorProfileText}</Value> · </> : null}
            <span>{advisorSourceLabel(advisor)}</span>
          </Now>
          {advisor.reason && (
            <p className="text-xs text-muted-foreground">
              Reason / 原因：{advisor.reason}
            </p>
          )}
          {(advisor.error || (advisor.reasons && advisor.reasons.length > 0)) && (
            <p role="alert" data-task-advisor-error="true" className="text-xs text-destructive">
              Unavailable / 不可用：
              {advisor.reasons && advisor.reasons.length > 0
                ? advisor.reasons.map((r) => ADVISOR_REASON_LABELS[r] ?? r).join(", ")
                : null}
              {advisor.error ? `${advisor.reasons?.length ? " — " : ""}${advisor.error}` : null}
            </p>
          )}
          {editable && (
            <>
              <select
                id={`${id}-advisor`}
                data-task-advisor-select="advisor"
                value={advisorSelected}
                disabled={busyRole !== null}
                onChange={(e) => {
                  const val = e.target.value;
                  if (val) void saveAdvisor("advisor", val);
                }}
                aria-describedby={`${id}-advisor-now${error ? ` ${id}-error` : ""}`}
                className={cn(SELECT, "h-11 sm:h-9")}
              >
                <option value="">
                  {advisor.state === "user"
                    ? "Select a compatible profile… / 选择兼容 Profile…"
                    : advisor.state === "pending"
                      ? "Waiting for Planner initialization / 等待规划者初始化"
                      : advisor.state === "off"
                        ? "Not enabled (pick one to enable) / 未启用（选择即按用户设置启用）"
                        : advisorProfileText
                          ? `Current: ${advisorProfileText}`
                          : "Select a compatible profile…"}
                </option>
                {advisor.compatible_profiles.map((item) => (
                  <option key={item.profile_id} value={item.profile_id} disabled={!item.compatible}>
                    {advisorOptionLabel(item)}
                  </option>
                ))}
              </select>
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                {busyRole === "advisor" && <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" aria-label="Saving" />}
                {advisor.state === "user" && busyRole === null && (
                  <button
                    type="button"
                    onClick={() => void saveAdvisor("advisor", null)}
                    className={cn("min-h-11 text-xs sm:min-h-0", LINK)}
                  >
                    Clear user setting / 清除用户设置
                  </button>
                )}
              </div>
            </>
          )}
        </div>

        <div className="min-w-0 space-y-1">
          <label htmlFor={`${id}-judge`} className={LABEL}>
            Advice check · 建议核验
          </label>
          <Now id={`${id}-judge-now`}>
            <Value>{judgeProfileText}</Value> · {judgeSourceText}
          </Now>
          {(judge.error || (judge.reasons && judge.reasons.length > 0)) && (
            <p role="alert" data-task-advice-check-error="true" className="text-xs text-destructive">
              Unavailable / 不可用：
              {judge.reasons && judge.reasons.length > 0
                ? judge.reasons.map((r) => ADVISOR_REASON_LABELS[r] ?? r).join(", ")
                : null}
              {judge.error ? `${judge.reasons?.length ? " — " : ""}${judge.error}` : null}
            </p>
          )}
          {editable && (
            <>
              <select
                id={`${id}-judge`}
                data-task-advisor-select="advice_check"
                value={judgeSelected}
                disabled={busyRole !== null}
                onChange={(e) => {
                  const val = e.target.value;
                  void saveAdvisor("advice_check", val || null);
                }}
                aria-describedby={`${id}-judge-now${error ? ` ${id}-error` : ""}`}
                className={cn(SELECT, "h-11 sm:h-9")}
              >
                <option value="">
                  {judgeSelected ? "Follow global default / 跟随全局默认" : `Default: ${judgeProfileText}`}
                </option>
                {judge.compatible_profiles.map((item) => (
                  <option key={item.profile_id} value={item.profile_id} disabled={!item.compatible}>
                    {advisorOptionLabel(item)}
                  </option>
                ))}
              </select>
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                {busyRole === "advice_check" && <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" aria-label="Saving" />}
                {judgeSelected && busyRole === null && (
                  <button
                    type="button"
                    onClick={() => void saveAdvisor("advice_check", null)}
                    className={cn("min-h-11 text-xs sm:min-h-0", LINK)}
                  >
                    Clear override / 恢复默认
                  </button>
                )}
              </div>
            </>
          )}
        </div>
      </div>
      <ErrorLine id={`${id}-error`} error={error} />
      {savedMsg && !error && (
        <p role="status" className="flex items-start gap-1 text-xs text-success">
          <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          <span>{savedMsg}</span>
        </p>
      )}
    </div>
  );
}

/**
 * The task's agents, one row per role: the Agent Profile that runs it and, for the Worker and the Reviewer, how many
 * run at once in the task, each with where it comes from. A task that has not completed (a restart runs a failed,
 * stopped or cancelled one with them) chooses its own profile per role and its own Worker and Reviewer limits.
 */
export function TaskAgentsSection({
  taskId,
  agents,
  onSaved,
}: {
  taskId: string;
  agents: TaskAgents;
  onSaved: (agents: TaskAgents) => void;
}) {
  const hintId = useId();
  const { roles, editable } = agents;
  return (
    <section aria-labelledby={`${hintId}-title`}>
      <h3 id={`${hintId}-title`} className="mb-2 flex items-center gap-1.5 text-sm font-semibold">
        <Bot className="h-4 w-4" aria-hidden="true" />
        Agents
      </h3>
      <div className="divide-y divide-border rounded-lg border border-border bg-card">
        {ROLES.map((role) => (
          <div key={role} className="space-y-2 px-4 py-3">
            <h4 className="text-sm font-medium">{roleLabel(role)}</h4>
            <div className="grid gap-4 sm:grid-cols-2">
              <ProfileField
                taskId={taskId}
                role={role}
                profile={roles[role].profile}
                editable={editable}
                onSaved={onSaved}
              />
              <PromptModeField
                taskId={taskId}
                role={role}
                mode={roles[role].system_prompt_mode}
                editable={editable}
                onSaved={onSaved}
              />
              {role !== "planner" && (
                <LimitField
                  taskId={taskId}
                  role={role}
                  limit={roles[role].concurrency}
                  editable={editable}
                  hintId={hintId}
                  onSaved={onSaved}
                />
              )}
            </div>
          </div>
        ))}
        {agents.advisor && (
          <TaskAdvisorRow
            taskId={taskId}
            advisor={agents.advisor}
            editable={editable}
            onSaved={onSaved}
          />
        )}
        <p id={hintId} className="px-4 py-3 text-[11px] text-muted-foreground">
          {editable
            ? `A chosen ${AGENT_PROFILE.name} runs that role for this task only. Limits: 1–${agents.concurrency_max}; lowering one stops nothing already running.`
            : `The task has completed: its ${AGENT_PROFILE.plural} and limits are shown, not changed.`}
        </p>
      </div>
    </section>
  );
}
