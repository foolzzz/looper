import { useCallback, useEffect, useId, useRef, useState } from "react";
import {
  Archive,
  Bot,
  ChevronDown,
  ChevronRight,
  Cpu,
  GitFork,
  Loader2,
  Plug,
  RotateCcw,
  Save,
  Sliders,
  Trash2,
  UserRound,
  X,
} from "lucide-react";
import { ConfirmDialog } from "@/components/confirm-dialog";
import { ManagerChatBindings, useManagerChatBindings } from "@/components/manager-chat-bindings";
import { ManagerCleanup } from "@/components/manager-cleanup";
import { ManagerInstalls } from "@/components/manager-installs";
import { ManagerSessions } from "@/components/manager-sessions";
import {
  ManagerForm,
  TemplateForm,
  TemplateRow,
} from "@/components/managers-settings";
import { RegistryList } from "@/components/registry-ui";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import {
  deleteManager,
  fetchAgentSettings,
  fetchManagerPersona,
  fetchRoleConfigs,
  resetRolePrompt,
  updateManager,
  updateManagerPersona,
  updateRoleConfig,
  updateRoleSettings,
  type AgentSettings,
  type ManagerInfo,
  type ManagerPersona,
  type RoleConfig,
} from "@/lib/api";
import {
  DEFAULT_DIGITAL_EMPLOYEE_NAME,
  DEFAULT_SECRETARY_NAME,
  digitalEmployeeDisplayName,
} from "@/components/work-agent-sessions";
import {
  splitToBackoffice,
  type SplitToBackofficeResult,
} from "@/lib/api-digital-employees";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { profileLabel, useRegistry } from "@/lib/use-registry";
import { cn } from "@/lib/utils";
import type { Binding } from "@/lib/chat-bindings-api";

const PERSONA_TOTAL = 600;
const PERSONA_FIELDS = [
  { key: "name", labelZh: "名字", labelEn: "Name", placeholderZh: "前台秘书", placeholderEn: "Front-Desk Secretary", limit: 20 },
  { key: "address", labelZh: "对你的称呼", labelEn: "How to address you", placeholderZh: "你", placeholderEn: "you", limit: 20 },
  { key: "tone", labelZh: "语气风格", labelEn: "Tone", placeholderZh: "简洁、直接、结论先行", placeholderEn: "Concise, direct", limit: 200 },
  { key: "notes", labelZh: "补充人设说明", labelEn: "Additional notes", placeholderZh: "工作习惯、输出风格等补充说明…", placeholderEn: "Working habits, formatting notes…", limit: 400 },
] as const;

const SELECT_CLS =
  "w-full rounded-md border border-input bg-background px-3 py-1.5 text-sm text-foreground " +
  "pointer-coarse:h-11 pointer-coarse:text-base focus:outline-none focus:ring-2 focus:ring-primary/50";

/** Inline editor for default Manager Persona (manager.persona) inside Digital Employee Center. */
function DefaultPersonaCard({
  highlighted,
  onSaved,
}: {
  highlighted: boolean;
  onSaved: () => void;
}) {
  const id = useId();
  const { tx } = useWorkLocale();
  const [draft, setDraft] = useState<ManagerPersona | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    let alive = true;
    setLoading(true);
    fetchManagerPersona()
      .then((value) => {
        if (alive) {
          setDraft(value);
          setError("");
        }
      })
      .catch((err) => {
        if (alive) setError(errorText(err));
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, []);

  const totalChars = draft
    ? (draft.name?.length ?? 0) +
      (draft.address?.length ?? 0) +
      (draft.tone?.length ?? 0) +
      (draft.notes?.length ?? 0)
    : 0;
  const overLimit = totalChars > PERSONA_TOTAL;

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!draft || overLimit) return;
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const saved = await updateManagerPersona(draft);
      setDraft(saved);
      setNotice(tx("人设与称呼已保存，将注入操作者会话启始上下文。", "Persona saved and applied to operator sessions."));
      onSaved();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Card
      data-config-section="persona"
      className={cn(
        "space-y-3 p-4 sm:p-5",
        highlighted && "ring-2 ring-primary/40",
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <UserRound className="h-4 w-4 text-primary" aria-hidden="true" />
          <h3 className="text-sm font-semibold text-foreground">
            {tx("人设与称呼 (Persona)", "Persona & Tone")}
          </h3>
          <Badge variant="outline" className="font-mono text-[10px]">
            manager.persona
          </Badge>
        </div>
        {draft && (
          <span
            className={cn(
              "font-mono text-[11px]",
              overLimit ? "text-destructive" : "text-muted-foreground",
            )}
          >
            {totalChars} / {PERSONA_TOTAL}
          </span>
        )}
      </div>
      <p className="text-xs text-muted-foreground">
        {tx(
          "控制该数字员工对你的称呼、回复语气与补充人设；在共享群聊中自动仅保留名称并隔离私密字段。",
          "Configures how this digital employee addresses you and communicates; private fields are automatically omitted in shared group chats.",
        )}
      </p>

      {loading ? (
        <div className="flex h-16 items-center justify-center">
          <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" aria-label={tx("加载中", "Loading")} />
        </div>
      ) : draft ? (
        <form onSubmit={handleSave} className="space-y-3">
          <div className="grid gap-3 sm:grid-cols-2">
            {PERSONA_FIELDS.map((field) => {
              const val = draft[field.key] ?? "";
              const isTextarea = field.key === "notes";
              return (
                <div key={field.key} className={cn("space-y-1", isTextarea && "sm:col-span-2")}>
                  <div className="flex items-center justify-between">
                    <label htmlFor={`${id}-${field.key}`} className="text-xs font-medium text-muted-foreground">
                      {tx(field.labelZh, field.labelEn)}
                    </label>
                    <span className="font-mono text-[10px] text-muted-foreground">
                      {val.length}/{field.limit}
                    </span>
                  </div>
                  {isTextarea ? (
                    <textarea
                      id={`${id}-${field.key}`}
                      rows={3}
                      maxLength={field.limit}
                      value={val}
                      placeholder={tx(field.placeholderZh, field.placeholderEn)}
                      onChange={(e) => setDraft({ ...draft, [field.key]: e.target.value })}
                      className="w-full resize-y rounded-md border border-input bg-background p-2.5 text-sm text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                    />
                  ) : (
                    <Input
                      id={`${id}-${field.key}`}
                      maxLength={field.limit}
                      value={val}
                      placeholder={tx(field.placeholderZh, field.placeholderEn)}
                      onChange={(e) => setDraft({ ...draft, [field.key]: e.target.value })}
                    />
                  )}
                </div>
              );
            })}
          </div>
          {error && (
            <div role="alert" className="flex items-start justify-between gap-2 rounded-md border border-destructive/30 bg-destructive/10 px-2.5 py-1.5 text-xs text-destructive">
              <span className="min-w-0 break-words">{error}</span>
              <button
                type="button"
                aria-label={tx("关闭错误提示", "Dismiss error")}
                onClick={() => setError("")}
                className="shrink-0 rounded p-0.5 hover:bg-destructive/15"
              >
                <X className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            </div>
          )}
          {notice && (
            <p role="status" className="text-xs text-success">
              {notice}
            </p>
          )}
          <div className="flex justify-end">
            <Button type="submit" size="sm" disabled={saving || overLimit} className="gap-1.5">
              {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
              {tx("保存人设", "Save Persona")}
            </Button>
          </div>
        </form>
      ) : (
        error && (
          <p role="alert" className="text-xs text-destructive">
            {error}
          </p>
        )
      )}
    </Card>
  );
}

/** Inline editor for default Manager Agent Profile & Core Role System Prompt (role_configs["manager"]). */
function DefaultRoleProfileAndPromptCard({
  highlightedProfile,
  highlightedPrompt,
  onSaved,
}: {
  highlightedProfile: boolean;
  highlightedPrompt: boolean;
  onSaved: () => void;
}) {
  const id = useId();
  const { tx } = useWorkLocale();
  const { registry } = useRegistry();
  const [roleConfig, setRoleConfig] = useState<RoleConfig | null>(null);
  const [agentSettings, setAgentSettings] = useState<AgentSettings | null>(null);
  const [profileId, setProfileId] = useState<string>("");
  const [promptDraft, setPromptDraft] = useState("");
  const [maxTurns, setMaxTurns] = useState<string>("");
  const [timeoutSec, setTimeoutSec] = useState<string>("0");
  const [loading, setLoading] = useState(true);
  const [savingProfile, setSavingProfile] = useState(false);
  const [savingPrompt, setSavingPrompt] = useState(false);
  const [confirmReset, setConfirmReset] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const [configs, settings] = await Promise.all([fetchRoleConfigs(), fetchAgentSettings()]);
      const mgrCfg = configs.find((c) => c.role === "manager") ?? null;
      setRoleConfig(mgrCfg);
      setAgentSettings(settings);
      setProfileId(settings.roles?.manager?.values?.profile_id ?? "");
      if (mgrCfg) {
        setPromptDraft(mgrCfg.system_prompt ?? "");
        setMaxTurns(mgrCfg.max_turns ? String(mgrCfg.max_turns) : "");
        setTimeoutSec(String(mgrCfg.timeout_seconds ?? 0));
      }
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const managerProfiles = (registry?.profiles ?? []).filter((p) => p.roles.includes("manager"));

  const handleSaveProfile = async (nextProfileId: string) => {
    const previous = profileId;
    setProfileId(nextProfileId);
    setSavingProfile(true);
    setError("");
    setNotice("");
    try {
      const next = await updateRoleSettings("manager", { profile_id: nextProfileId || null });
      setAgentSettings(next);
      setNotice(tx("基座 Agent Profile 已更新。", "Agent Profile updated."));
      onSaved();
    } catch (err) {
      setProfileId(previous);
      setError(errorText(err));
    } finally {
      setSavingProfile(false);
    }
  };

  const handleSavePrompt = async (e: React.FormEvent) => {
    e.preventDefault();
    setSavingPrompt(true);
    setError("");
    setNotice("");
    try {
      const updated = await updateRoleConfig("manager", {
        system_prompt: promptDraft,
        max_turns: maxTurns.trim() ? Number(maxTurns) : 0,
        timeout_seconds: timeoutSec.trim() ? Number(timeoutSec) : 0,
      });
      setRoleConfig(updated);
      setPromptDraft(updated.system_prompt ?? "");
      setNotice(tx("核心角色提示词 (SOUL) 与执行限额已保存。", "Core role prompt (SOUL) and limits saved."));
      onSaved();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setSavingPrompt(false);
    }
  };

  const handleResetPrompt = async () => {
    setSavingPrompt(true);
    setError("");
    setNotice("");
    try {
      const reset = await resetRolePrompt("manager");
      setRoleConfig(reset);
      setPromptDraft(reset.system_prompt ?? "");
      setConfirmReset(false);
      setNotice(tx("已恢复为系统推荐的默认提示词。", "Restored default recommended system prompt."));
      onSaved();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setSavingPrompt(false);
    }
  };

  const effectiveProfileObj = agentSettings?.roles?.manager?.effective?.profile?.value;
  const effectiveProfile = effectiveProfileObj?.name || effectiveProfileObj?.profile_id;

  return (
    <Card
      data-config-section="role_prompt"
      className={cn(
        "space-y-4 p-4 sm:p-5",
        (highlightedProfile || highlightedPrompt) && "ring-2 ring-primary/40",
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Cpu className="h-4 w-4 text-primary" aria-hidden="true" />
          <h3 className="text-sm font-semibold text-foreground">
            {tx("基座模型与核心系统提示词 (SOUL)", "Base Agent Profile & Core System Prompt (SOUL)")}
          </h3>
          <Badge variant="outline" className="font-mono text-[10px]">
            role_configs[manager]
          </Badge>
        </div>
        {effectiveProfile && (
          <Badge variant="default" className="font-mono text-[10px]">
            {tx("当前生效", "Effective")}: {effectiveProfile}
          </Badge>
        )}
      </div>

      {loading ? (
        <div className="flex h-20 items-center justify-center">
          <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" aria-label={tx("加载中", "Loading")} />
        </div>
      ) : (
        <div className="space-y-4">
          {/* Agent Profile picker */}
          <div
            data-config-section="profile"
            className={cn(
              "space-y-1.5 rounded-md border border-border/70 bg-muted/20 p-3",
              highlightedProfile && "border-primary/50",
            )}
          >
            <div className="flex items-center justify-between gap-2">
              <label htmlFor={`${id}-role-profile`} className="text-xs font-medium text-foreground">
                {tx("数字员工 Agent Profile", "Digital Employee Agent Profile")}
              </label>
              {savingProfile && <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" />}
            </div>
            <select
              id={`${id}-role-profile`}
              value={profileId}
              disabled={savingProfile}
              onChange={(e) => void handleSaveProfile(e.target.value)}
              className={SELECT_CLS}
            >
              <option value="">{tx("跟随全局系统默认 Profile", "Follow system default profile")}</option>
              {managerProfiles.map((p) => (
                <option key={p.profile_id} value={p.profile_id}>
                  {profileLabel(p)}
                </option>
              ))}
            </select>
            <p className="text-[11px] text-muted-foreground">
              {tx(
                "修改立即作用于下次新启动的会话；如需配置 Harness、环境变量或单次预算，可进入",
                "Applies to subsequent sessions; configure Harness, env vars, or run budget in",
              )}{" "}
              <a href="#employee/roles/manager" className="font-medium text-primary underline underline-offset-2">
                {tx("角色与模型 → Manager", "Roles → Manager")}
              </a>
              {tx("。", ".")}
            </p>
          </div>

          {/* Core System Prompt & limits */}
          {roleConfig && (
            <form onSubmit={handleSavePrompt} className="space-y-3" data-config-section="prompt">
              <div className="grid gap-3 sm:grid-cols-2">
                <div className="space-y-1">
                  <label htmlFor={`${id}-max-turns`} className="text-xs font-medium text-muted-foreground">
                    {tx("单回合最大轮次 (Max Turns)", "Max Turns")}
                  </label>
                  <Input
                    id={`${id}-max-turns`}
                    type="number"
                    min={0}
                    max={100000}
                    placeholder={tx("留空使用默认值", "Default")}
                    value={maxTurns}
                    onChange={(e) => setMaxTurns(e.target.value)}
                  />
                </div>
                <div className="space-y-1">
                  <label htmlFor={`${id}-timeout`} className="text-xs font-medium text-muted-foreground">
                    {tx("超时时间（秒，0 = 不限）", "Timeout (seconds, 0 = unlimited)")}
                  </label>
                  <Input
                    id={`${id}-timeout`}
                    type="number"
                    min={0}
                    value={timeoutSec}
                    onChange={(e) => setTimeoutSec(e.target.value)}
                  />
                </div>
              </div>

              <div className="space-y-1">
                <div className="flex items-center justify-between gap-2">
                  <label htmlFor={`${id}-system-prompt`} className="text-xs font-medium text-muted-foreground">
                    {tx("核心系统提示词 (Role Prompt / SOUL)", "Core System Prompt (Role Prompt / SOUL)")}
                  </label>
                  <span className="font-mono text-[10px] text-muted-foreground">
                    {promptDraft.length.toLocaleString()} {tx("字符", "chars")}
                  </span>
                </div>
                <textarea
                  id={`${id}-system-prompt`}
                  rows={10}
                  value={promptDraft}
                  onChange={(e) => setPromptDraft(e.target.value)}
                  className="w-full resize-y rounded-md border border-input bg-background p-3 font-mono text-xs leading-relaxed text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                />
              </div>

              {error && (
                <div role="alert" className="flex items-start justify-between gap-2 rounded-md border border-destructive/30 bg-destructive/10 px-2.5 py-1.5 text-xs text-destructive">
                  <span className="min-w-0 break-words">{error}</span>
                  <button
                    type="button"
                    aria-label={tx("关闭错误提示", "Dismiss error")}
                    onClick={() => setError("")}
                    className="shrink-0 rounded p-0.5 hover:bg-destructive/15"
                  >
                    <X className="h-3.5 w-3.5" aria-hidden="true" />
                  </button>
                </div>
              )}
              {notice && (
                <p role="status" className="text-xs text-success">
                  {notice}
                </p>
              )}

              <div className="flex flex-wrap items-center justify-between gap-2">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={savingPrompt}
                  onClick={() => setConfirmReset(true)}
                  className="gap-1.5 text-xs"
                >
                  <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                  {tx("恢复默认提示词", "Reset to Default Prompt")}
                </Button>
                <Button type="submit" size="sm" disabled={savingPrompt} className="gap-1.5">
                  {savingPrompt ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
                  {tx("保存核心提示词", "Save Core Prompt")}
                </Button>
              </div>
            </form>
          )}
        </div>
      )}

      {confirmReset && (
        <ConfirmDialog
          title={tx("确认恢复默认系统提示词", "Reset Core System Prompt")}
          onClose={() => {
            if (!savingPrompt) setConfirmReset(false);
          }}
        >
          <div className="space-y-3 text-xs">
            <p className="text-muted-foreground">
              {tx(
                "将覆盖当前自定义的数字员工系统提示词并恢复为 Looper 推荐默认版本。",
                "This replaces your customized system prompt with Looper's recommended default.",
              )}
            </p>
            <div className="flex gap-2">
              <Button type="button" size="sm" disabled={savingPrompt} onClick={() => void handleResetPrompt()}>
                {tx("确认恢复", "Confirm Reset")}
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={savingPrompt}
                onClick={() => setConfirmReset(false)}
              >
                {tx("取消", "Cancel")}
              </Button>
            </div>
          </div>
        </ConfirmDialog>
      )}
    </Card>
  );
}

/** Collapsible maintenance card to split domain assets from builtin secretary into a back-office employee. */
function SplitToBackofficeCard({
  manager,
  reloadManagers,
  onSaved,
}: {
  manager: ManagerInfo;
  reloadManagers: () => Promise<void>;
  onSaved: () => void;
}) {
  const id = useId();
  const { locale, tx } = useWorkLocale();
  const initialCustomName =
    digitalEmployeeDisplayName(manager.name) !== DEFAULT_DIGITAL_EMPLOYEE_NAME
      ? manager.name.trim()
      : "";
  const [open, setOpen] = useState(false);
  const [targetKey, setTargetKey] = useState("");
  const [targetName, setTargetName] = useState(initialCustomName);
  const [secretaryName, setSecretaryName] = useState(
    locale === "en" ? "Front-Desk Secretary" : DEFAULT_SECRETARY_NAME,
  );
  const [moveTemplates, setMoveTemplates] = useState(true);
  const [movePlaybooks, setMovePlaybooks] = useState(true);
  const [moveBindingsAndRules, setMoveBindingsAndRules] = useState(true);
  const [enableDelegation, setEnableDelegation] = useState(true);
  const [preview, setPreview] = useState<SplitToBackofficeResult | null>(null);
  const [busyMode, setBusyMode] = useState<"preview" | "confirm" | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    const custom =
      digitalEmployeeDisplayName(manager.name) !== DEFAULT_DIGITAL_EMPLOYEE_NAME
        ? manager.name.trim()
        : "";
    setTargetName(custom);
    setPreview(null);
  }, [manager.id, manager.name]);

  const invalidatePreview = () => {
    setPreview(null);
    setError("");
    setNotice("");
  };

  const buildPayload = (dryRun: boolean) => ({
    target_key: targetKey.trim(),
    ...(targetName.trim() ? { target_name: targetName.trim() } : {}),
    ...(secretaryName.trim() ? { secretary_name: secretaryName.trim() } : {}),
    move_templates: moveTemplates,
    move_playbooks: movePlaybooks,
    move_bindings_and_rules: moveBindingsAndRules,
    enable_delegation: enableDelegation,
    dry_run: dryRun,
  });

  const handlePreview = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!targetKey.trim()) {
      setError(tx("请先填写目标后台数字员工 Key（例如 domain-ops）。", "Please enter a target employee key (e.g. domain-ops)."));
      return;
    }
    setBusyMode("preview");
    setError("");
    setNotice("");
    try {
      const res = await splitToBackoffice(buildPayload(true));
      setPreview(res);
    } catch (err) {
      setPreview(null);
      setError(errorText(err));
    } finally {
      setBusyMode(null);
    }
  };

  const handleConfirm = async () => {
    if (!preview || !targetKey.trim()) return;
    setBusyMode("confirm");
    setError("");
    setNotice("");
    try {
      const res = await splitToBackoffice(buildPayload(false));
      setPreview(null);
      setTargetKey("");
      setNotice(
        tx(
          `已完成拆分：后台数字员工「${res.target_name}」(${res.target_manager_id}) 已就绪，前台秘书已恢复为「${res.secretary_name}」。`,
          `Split complete: back-office employee "${res.target_name}" (${res.target_manager_id}) is ready, and front-desk secretary is "${res.secretary_name}".`,
        ),
      );
      await reloadManagers();
      onSaved();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyMode(null);
    }
  };

  return (
    <Card data-config-section="split_to_backoffice" className="p-3 sm:p-4">
      <button
        type="button"
        data-split-backoffice-toggle=""
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center justify-between gap-2 text-left text-xs font-medium text-muted-foreground transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11"
      >
        <span className="inline-flex min-w-0 items-center gap-2">
          <GitFork className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
          <span className="truncate font-semibold text-foreground">
            {tx("拆分为后台数字员工（恢复内置前台秘书）", "Split Domain Work to Back-Office Employee")}
          </span>
        </span>
        {open ? (
          <ChevronDown className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        ) : (
          <ChevronRight className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        )}
      </button>

      {open && (
        <div
          data-split-backoffice-panel=""
          className="mt-3 space-y-3 border-t border-border/60 pt-3"
        >
          <p className="text-xs text-muted-foreground">
            {tx(
              "将当前内置实例中积累的垂直领域模板、职责手册、群聊绑定、路由规则、触发器、盯防与账本迁移至独立的后台数字员工，并恢复轻量、通用的内置前台秘书身份。",
              "Migrate domain-specific templates, playbooks, chat bindings, routing rules, triggers, watches, and ledger items into a dedicated back-office Digital Employee while restoring the built-in Front-Desk Secretary.",
            )}
          </p>

          <form onSubmit={handlePreview} className="space-y-3">
            <div className="grid gap-3 sm:grid-cols-3">
              <div className="space-y-1">
                <label htmlFor={`${id}-target-key`} className="text-xs font-medium text-muted-foreground">
                  {tx("目标员工 Key", "Target Key")}
                </label>
                <Input
                  id={`${id}-target-key`}
                  data-split-target-key=""
                  value={targetKey}
                  disabled={busyMode !== null}
                  placeholder="domain-ops"
                  onChange={(e) => {
                    setTargetKey(e.target.value);
                    invalidatePreview();
                  }}
                />
              </div>
              <div className="space-y-1">
                <label htmlFor={`${id}-target-name`} className="text-xs font-medium text-muted-foreground">
                  {tx("目标显示名称", "Target Display Name")}
                </label>
                <Input
                  id={`${id}-target-name`}
                  data-split-target-name=""
                  value={targetName}
                  disabled={busyMode !== null}
                  placeholder={tx("留空沿用 Key", "Defaults to key")}
                  onChange={(e) => {
                    setTargetName(e.target.value);
                    invalidatePreview();
                  }}
                />
              </div>
              <div className="space-y-1">
                <label htmlFor={`${id}-secretary-name`} className="text-xs font-medium text-muted-foreground">
                  {tx("前台秘书名称", "Secretary Name")}
                </label>
                <Input
                  id={`${id}-secretary-name`}
                  data-split-secretary-name=""
                  value={secretaryName}
                  disabled={busyMode !== null}
                  placeholder={tx(DEFAULT_SECRETARY_NAME, "Front-Desk Secretary")}
                  onChange={(e) => {
                    setSecretaryName(e.target.value);
                    invalidatePreview();
                  }}
                />
              </div>
            </div>

            <div className="grid gap-2 rounded-md border border-border/70 bg-muted/20 p-3 sm:grid-cols-2">
              <label className="flex items-center gap-2 text-xs text-foreground">
                <input
                  type="checkbox"
                  checked={moveTemplates}
                  disabled={busyMode !== null}
                  onChange={(e) => {
                    setMoveTemplates(e.target.checked);
                    invalidatePreview();
                  }}
                  className="h-3.5 w-3.5 rounded border-input accent-primary"
                />
                <span>{tx("迁移任务模板 (Templates)", "Move task templates")}</span>
              </label>
              <label className="flex items-center gap-2 text-xs text-foreground">
                <input
                  type="checkbox"
                  checked={movePlaybooks}
                  disabled={busyMode !== null}
                  onChange={(e) => {
                    setMovePlaybooks(e.target.checked);
                    invalidatePreview();
                  }}
                  className="h-3.5 w-3.5 rounded border-input accent-primary"
                />
                <span>{tx("迁移职责手册 (Playbooks)", "Move playbooks")}</span>
              </label>
              <label className="flex items-center gap-2 text-xs text-foreground">
                <input
                  type="checkbox"
                  checked={moveBindingsAndRules}
                  disabled={busyMode !== null}
                  onChange={(e) => {
                    setMoveBindingsAndRules(e.target.checked);
                    invalidatePreview();
                  }}
                  className="h-3.5 w-3.5 rounded border-input accent-primary"
                />
                <span>{tx("迁移群聊绑定、路由规则与盯防", "Move chat bindings, rules & watches")}</span>
              </label>
              <label className="flex items-center gap-2 text-xs text-foreground">
                <input
                  type="checkbox"
                  checked={enableDelegation}
                  disabled={busyMode !== null}
                  onChange={(e) => {
                    setEnableDelegation(e.target.checked);
                    invalidatePreview();
                  }}
                  className="h-3.5 w-3.5 rounded border-input accent-primary"
                />
                <span>{tx("启用前台委派 (looper_delegate)", "Enable delegation (looper_delegate)")}</span>
              </label>
            </div>

            {error && (
              <div role="alert" className="flex items-start justify-between gap-2 rounded-md border border-destructive/30 bg-destructive/10 px-2.5 py-1.5 text-xs text-destructive">
                <span className="min-w-0 break-words">{error}</span>
                <button
                  type="button"
                  aria-label={tx("关闭错误提示", "Dismiss error")}
                  onClick={() => setError("")}
                  className="shrink-0 rounded p-0.5 hover:bg-destructive/15"
                >
                  <X className="h-3.5 w-3.5" aria-hidden="true" />
                </button>
              </div>
            )}

            {notice && (
              <p role="status" className="text-xs text-success">
                {notice}
              </p>
            )}

            {preview && (
              <div
                data-split-preview-summary=""
                className="space-y-2 rounded-md border border-primary/30 bg-primary/5 p-3 text-xs"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-semibold text-foreground">
                    {tx("拆分预览（Dry-run）", "Split Preview (Dry-run)")}
                  </span>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <Badge variant="outline" className="font-mono text-[10px]">
                      {preview.target_manager_id}
                    </Badge>
                    {preview.reactivated_deleted && (
                      <Badge variant="warning" className="text-[10px]">
                        {tx("将重新激活已删除 Key", "Will reactivate deleted key")}
                      </Badge>
                    )}
                  </div>
                </div>
                <p className="text-muted-foreground">
                  {tx(
                    `目标员工：「${preview.target_name}」 · 前台秘书：「${preview.secretary_name}」 · 委派：${preview.delegation_enabled ? "开启" : "保持原状"}`,
                    `Target: "${preview.target_name}" · Secretary: "${preview.secretary_name}" · Delegation: ${preview.delegation_enabled ? "Enabled" : "Unchanged"}`,
                  )}
                </p>
                <div className="grid grid-cols-2 gap-1.5 text-[11px] sm:grid-cols-4">
                  <div className="rounded border border-border/60 bg-background px-2 py-1">
                    <span className="text-muted-foreground">{tx("模板", "Templates")}: </span>
                    <span className="font-mono font-medium">{preview.moved_templates.length}</span>
                  </div>
                  <div className="rounded border border-border/60 bg-background px-2 py-1">
                    <span className="text-muted-foreground">{tx("职责手册", "Playbooks")}: </span>
                    <span className="font-mono font-medium">{preview.moved_playbooks.length}</span>
                  </div>
                  <div className="rounded border border-border/60 bg-background px-2 py-1">
                    <span className="text-muted-foreground">{tx("群聊绑定", "Bindings")}: </span>
                    <span className="font-mono font-medium">{preview.moved_chat_bindings}</span>
                  </div>
                  <div className="rounded border border-border/60 bg-background px-2 py-1">
                    <span className="text-muted-foreground">{tx("路由规则", "Rules")}: </span>
                    <span className="font-mono font-medium">{preview.moved_routing_rules}</span>
                  </div>
                  <div className="rounded border border-border/60 bg-background px-2 py-1">
                    <span className="text-muted-foreground">{tx("触发器", "Triggers")}: </span>
                    <span className="font-mono font-medium">{preview.moved_triggers}</span>
                  </div>
                  <div className="rounded border border-border/60 bg-background px-2 py-1">
                    <span className="text-muted-foreground">{tx("实体盯防", "Watches")}: </span>
                    <span className="font-mono font-medium">{preview.moved_watches}</span>
                  </div>
                  <div className="rounded border border-border/60 bg-background px-2 py-1">
                    <span className="text-muted-foreground">{tx("账本条目", "Ledger")}: </span>
                    <span className="font-mono font-medium">{preview.moved_ledger_items}</span>
                  </div>
                </div>
              </div>
            )}

            <div className="flex flex-wrap items-center justify-end gap-2">
              <Button
                type="submit"
                size="sm"
                variant="outline"
                data-split-preview-btn=""
                disabled={busyMode !== null || !targetKey.trim()}
                className="gap-1.5 text-xs"
              >
                {busyMode === "preview" && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
                {tx("预览拆分", "Preview Split")}
              </Button>
              {preview && (
                <Button
                  type="button"
                  size="sm"
                  data-split-confirm-btn=""
                  disabled={busyMode !== null}
                  onClick={() => void handleConfirm()}
                  className="gap-1.5 text-xs"
                >
                  {busyMode === "confirm" && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
                  {tx("确认拆分", "Confirm Split")}
                </Button>
              )}
            </div>
          </form>
        </div>
      )}
    </Card>
  );
}

/** Unified Configuration tab: Identity, Routing, Scope, Persona, Base Profile & Prompt, Task Templates. */
export function DigitalEmployeeConfigPanel({
  manager,
  focusSection,
  reloadManagers,
  onConfigSaved,
  onDeleted,
}: {
  manager: ManagerInfo;
  focusSection?: string | null;
  reloadManagers: () => Promise<void>;
  onConfigSaved: () => void;
  onDeleted: () => void;
}) {
  const { tx } = useWorkLocale();
  const containerRef = useRef<HTMLDivElement>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [archiving, setArchiving] = useState(false);
  const [deleteError, setDeleteError] = useState("");
  const [savedNotice, setSavedNotice] = useState("");
  const [formResetNonce, setFormResetNonce] = useState(0);

  useEffect(() => {
    if (!focusSection || !containerRef.current) return;
    let target = containerRef.current.querySelector<HTMLElement>(
      `[data-config-section="${focusSection}"]`,
    );
    if (!target && !manager.builtin && (focusSection === "profile" || focusSection === "prompt" || focusSection === "scope")) {
      target = containerRef.current.querySelector<HTMLElement>('[data-config-section="identity"]');
    }
    if (target && typeof target.scrollIntoView === "function") {
      target.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }, [focusSection, manager.id, manager.builtin]);

  const handleToggleArchive = async () => {
    setArchiving(true);
    setDeleteError("");
    try {
      await updateManager(manager.id, { archived: !manager.archived });
      await reloadManagers();
      onConfigSaved();
    } catch (err) {
      setDeleteError(errorText(err));
    } finally {
      setArchiving(false);
    }
  };

  const handleDelete = async () => {
    setDeleting(true);
    setDeleteError("");
    try {
      await deleteManager(manager.id, { reassign_dependents: !manager.enabled });
      setConfirmDelete(false);
      await reloadManagers();
      onDeleted();
    } catch (err) {
      setDeleteError(errorText(err));
    } finally {
      setDeleting(false);
    }
  };

  return (
    <div ref={containerRef} data-employee-config-panel="" className="space-y-4">
      {/* Identity, Routing & Scope Card */}
      <Card
        data-config-section={focusSection === "scope" ? "scope" : "identity"}
        className={cn(
          "space-y-3 p-4 sm:p-5",
          (focusSection === "scope" ||
            focusSection === "identity" ||
            (!manager.builtin && (focusSection === "prompt" || focusSection === "profile"))) &&
            "ring-2 ring-primary/40",
        )}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Sliders className="h-4 w-4 text-primary" aria-hidden="true" />
            <h3 className="text-sm font-semibold text-foreground">
              {manager.builtin
                ? tx("身份、路由与访问范围", "Identity, Routing & Access Scope")
                : tx("身份、模型、提示词与权限边界", "Identity, Profile, Prompt & Scope")}
            </h3>
            <Badge variant="outline" className="font-mono text-[10px]">
              {manager.id}
            </Badge>
          </div>
          {!manager.builtin && (
            <div className="flex items-center gap-1.5">
              {!manager.enabled && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={archiving}
                  onClick={() => void handleToggleArchive()}
                  className="h-7 gap-1 text-xs"
                >
                  {archiving ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                  ) : manager.archived ? (
                    <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                  ) : (
                    <Archive className="h-3.5 w-3.5" aria-hidden="true" />
                  )}
                  {manager.archived ? tx("恢复员工", "Restore") : tx("归档员工", "Archive")}
                </Button>
              )}
              <Button
                type="button"
                size="sm"
                variant="ghost"
                onClick={() => setConfirmDelete(true)}
                className="h-7 gap-1 text-xs text-destructive hover:bg-destructive/10 hover:text-destructive"
              >
                <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                {tx("删除员工", "Delete")}
              </Button>
            </div>
          )}
        </div>

        {savedNotice && (
          <p role="status" className="text-xs text-success">
            {savedNotice}
          </p>
        )}

        <ManagerForm
          key={`${manager.id}:${manager.revision ?? 0}:${formResetNonce}`}
          manager={manager}
          hideRolesLink
          reload={async () => {
            await reloadManagers();
            onConfigSaved();
            setSavedNotice(tx("基础配置已保存。", "Configuration saved."));
            window.setTimeout(() => setSavedNotice(""), 2500);
          }}
          onDone={() => {
            setFormResetNonce((n) => n + 1);
          }}
        />
      </Card>

      {/* Default builtin employee: inline Persona + Role Profile & Core System Prompt */}
      {manager.builtin && (
        <>
          <DefaultPersonaCard
            highlighted={focusSection === "persona"}
            onSaved={onConfigSaved}
          />
          <DefaultRoleProfileAndPromptCard
            highlightedProfile={focusSection === "profile"}
            highlightedPrompt={focusSection === "prompt"}
            onSaved={onConfigSaved}
          />
          <SplitToBackofficeCard
            manager={manager}
            reloadManagers={reloadManagers}
            onSaved={onConfigSaved}
          />
        </>
      )}

      {/* Scenario employee: Task Templates */}
      {!manager.builtin && (
        <Card
          data-config-section="templates"
          className={cn(
            "space-y-3 p-4 sm:p-5",
            focusSection === "templates" && "ring-2 ring-primary/40",
          )}
        >
          <div className="flex items-center gap-2">
            <Bot className="h-4 w-4 text-primary" aria-hidden="true" />
            <h3 className="text-sm font-semibold text-foreground">
              {tx("任务模板 (Task Templates)", "Task Templates")}
            </h3>
          </div>
          <RegistryList
            title={tx("模板列表", "Templates")}
            hint={tx("该场景数字员工创建任务时可复用的结构化参数模板。", "Structured task templates used by this scenario employee.")}
            addLabel={tx("新增模板", "Add template")}
            form={(close) => (
              <TemplateForm
                manager={manager}
                template={null}
                reload={async () => {
                  await reloadManagers();
                  onConfigSaved();
                }}
                onDone={close}
              />
            )}
          >
            {(manager.templates ?? []).map((t) => (
              <TemplateRow
                key={t.key}
                manager={manager}
                template={t}
                reload={async () => {
                  await reloadManagers();
                  onConfigSaved();
                }}
              />
            ))}
          </RegistryList>
        </Card>
      )}

      {confirmDelete && (
        <ConfirmDialog
          title={tx(`确认删除数字员工「${manager.name}」`, `Delete Digital Employee "${manager.name}"`)}
          onClose={() => {
            if (!deleting) setConfirmDelete(false);
          }}
        >
          <div className="space-y-3 text-xs">
            <p className="text-muted-foreground">
              {manager.enabled
                ? tx(
                    "删除后该员工不再出现在数字员工列表中，历史会话数据会保留且其 Key 不可复用。",
                    "Its conversations remain stored but it will no longer appear in the roster, and its key cannot be reused.",
                  )
                : tx(
                    "该停用员工的历史任务与定时计划（置为停用）将安全转挂至数字员工名下保存，残留群聊绑定会被清理，其 Key 不可复用。",
                    "Historical tasks and disabled schedules will be safely reassigned to preserve history, leftover chat bindings will be cleared, and its key cannot be reused.",
                  )}
            </p>
            {deleteError && (
              <p role="alert" className="text-destructive">
                {deleteError}
              </p>
            )}
            <div className="flex gap-2">
              <Button
                type="button"
                size="sm"
                variant="destructive"
                disabled={deleting}
                onClick={() => void handleDelete()}
              >
                {deleting && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                {tx("确认删除", "Confirm Delete")}
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={deleting}
                onClick={() => setConfirmDelete(false)}
              >
                {tx("取消", "Cancel")}
              </Button>
            </div>
          </div>
        </ConfirmDialog>
      )}
    </div>
  );
}

/** Unified Skills, MCP, Chat Bindings & Sessions tab inside Digital Employee Center. */
export function DigitalEmployeeBindingsPanel({
  manager,
  managers,
  focusSection,
  reloadManagers,
  onConfigSaved,
}: {
  manager: ManagerInfo;
  managers: ManagerInfo[];
  focusSection?: string | null;
  reloadManagers: () => Promise<void>;
  onConfigSaved: () => void;
}) {
  const { tx } = useWorkLocale();
  const containerRef = useRef<HTMLDivElement>(null);
  const snapshot = useManagerChatBindings();
  const { bindings: chatBindings, ...chatState } = snapshot;
  const { refresh: refreshChats } = chatState;
  const [cleanupOpen, setCleanupOpen] = useState(false);

  useEffect(() => {
    void refreshChats();
  }, [refreshChats, manager.id]);

  useEffect(() => {
    if (!focusSection || !containerRef.current) return;
    const target = containerRef.current.querySelector<HTMLElement>(
      `[data-config-section="${focusSection}"]`,
    );
    if (target && typeof target.scrollIntoView === "function") {
      target.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }, [focusSection, manager.id]);

  const employeeBindings: Binding[] = (chatBindings ?? []).filter(
    (b) => b.manager_id === manager.id,
  );
  const hasScenarios = managers.some((m) => !m.builtin);

  return (
    <div ref={containerRef} data-employee-bindings-panel="" className="space-y-4">
      {/* Mounted Skills, Plugins & MCP */}
      <Card
        data-config-section="installs"
        className={cn("space-y-3 p-4 sm:p-5", focusSection === "installs" && "ring-2 ring-primary/40")}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Plug className="h-4 w-4 text-primary" aria-hidden="true" />
            <h3 className="text-sm font-semibold text-foreground">
              {tx("已挂载 Skills、插件与 MCP", "Mounted Skills, Plugins & MCP")}
            </h3>
          </div>
          <a href="#employee/catalog" className="text-xs font-medium text-primary underline underline-offset-2">
            {tx("管理全局技能与 MCP 库 →", "Manage global Skills & MCP →")}
          </a>
        </div>
        <ManagerInstalls manager={manager} hasScenarios={hasScenarios} />
      </Card>

      {/* Channel / Chat Bindings */}
      <Card data-config-section="bindings" className="space-y-3 p-4 sm:p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-semibold text-foreground">
            {tx("飞书 / Telegram 群聊与会话绑定", "Chat & Channel Bindings")}
          </h3>
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={snapshot.busy}
            onClick={() => void snapshot.refresh()}
            className="h-7 text-xs"
          >
            {snapshot.error ? tx("重试加载群聊", "Retry chats") : tx("刷新群聊列表", "Refresh chats")}
          </Button>
        </div>
        {snapshot.error && (
          <p role="alert" className="text-xs text-destructive">
            {snapshot.error}
          </p>
        )}
        <ManagerChatBindings
          manager={manager}
          managers={managers}
          bindings={employeeBindings}
          snapshot={chatState}
          reload={async () => {
            await reloadManagers();
            onConfigSaved();
          }}
        />
      </Card>

      {/* Scenario Employee Sessions */}
      {!manager.builtin && (
        <Card className="space-y-3 p-4 sm:p-5">
          <h3 className="text-sm font-semibold text-foreground">
            {tx("独立会话管理", "Employee Sessions")}
          </h3>
          <ManagerSessions managerId={manager.id} />
        </Card>
      )}

      {/* Low-frequency Maintenance (collapsed by default) */}
      <Card className="p-3 sm:p-4">
        <button
          type="button"
          onClick={() => setCleanupOpen((v) => !v)}
          aria-expanded={cleanupOpen}
          className="flex w-full items-center justify-between text-left text-xs font-medium text-muted-foreground hover:text-foreground"
        >
          <span>{tx("低频维护：已停用员工与历史会话清理", "Maintenance: Inactive Employees & Session Cleanup")}</span>
          {cleanupOpen ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
        </button>
        {cleanupOpen && (
          <div className="mt-3 border-t border-border/60 pt-3">
            <ManagerCleanup />
          </div>
        )}
      </Card>
    </div>
  );
}
