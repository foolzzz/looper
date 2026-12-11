import { ModelModes } from "@/components/model-modes";
import { useCallback, useEffect, useId, useState } from "react";
import {
  AlertCircle,
  AlertTriangle,
  Ban,
  CheckCircle2,
  ChevronDown,
  ExternalLink,
  Link2,
  Loader2,
  Puzzle,
  RefreshCw,
} from "lucide-react";
import { ProviderNotices } from "@/components/provider-notices";
import { SELECT } from "@/components/registry-ui";
import { SettingWarnings } from "@/components/setting-warnings";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardHeader } from "@/components/ui/card";
import type { ProviderNotice } from "@/lib/api";
import {
  clearModelUse,
  fetchModelUses,
  setModelUse,
  type ModelUseFollows,
  type ModelUseCompatibleProfile,
  type ModelUseItem,
  type ModelUseOverrides,
} from "@/lib/api-model-uses";
import { V1Error } from "@/lib/v1";
import { settingsHref } from "@/lib/settings-pages";
import { settingsTargetHash } from "@/lib/settings-target";
import { cn } from "@/lib/utils";

const GROUP_ORDER = [
  "conversation",
  "task_execution",
  "message_processing",
  "platform_feature",
  "review_advice",
  "memory",
] as const;

const GROUP_LABELS: Record<string, { title: string; hint: string }> = {
  conversation: { title: "对话", hint: "与操作者交互的常驻管家会话及其派生回合" },
  task_execution: { title: "任务执行", hint: "任务规划、步骤执行、评审、咨询、探索与任务管家" },
  message_processing: { title: "消息处理", hint: "消息订阅读取、线索提取、意图分类与回溯（各用途可独立配置，未单独固定时继承 processor 角色层）" },
  platform_feature: { title: "平台功能", hint: "由用户按任务启用并在任务下配置模型的平台功能；此处设置仅作为全局缺省候选" },
  review_advice: { title: "对外审查", hint: "在对外动作发出前进行审查" },
  memory: { title: "记忆", hint: "私密运行中的记忆起草与记忆复盘" },
};

const USE_COPY: Record<string, { title: string; purpose: string }> = {
  manager: { title: "管家", purpose: "与操作者对话的常驻会话。" },
  "manager.background": { title: "管家后台巡检", purpose: "会话空闲时自动执行的管家回合。" },
  "manager.handoff": { title: "管家切换交接", purpose: "当前管家会话切换至另一 Profile 前写出的交接回合。" },
  background_model: {
    title: "运行时后台模型",
    purpose: "运行时内部辅助请求（标题、摘要、轻量副任务）使用的模型，由当前生效 Profile 的模型目录项（CatalogModel.background_model）决定。",
  },
  chat_router: { title: "多管家路由", purpose: "在多管家群聊中不带工具为模糊消息选择目标管家。" },
  planner: { title: "规划者", purpose: "拆解任务计划并维持任务的常驻会话。" },
  worker: { title: "执行者", purpose: "执行任务的单个步骤。" },
  reviewer: { title: "评审者", purpose: "验收任务的单个步骤。" },
  consult: { title: "房间咨询", purpose: "以所跟随的执行者或评审者座位身份回答只读问题。" },
  explorer: { title: "探索者", purpose: "在不修改项目的前提下只读探索项目。" },
  task_manager: { title: "任务管家", purpose: "运行在 Claude Code 沙箱内的操作者任务管家。" },
  gate: { title: "关卡答复", purpose: "规划者响应用户关卡的回合。" },
  "processor.subscription": { title: "消息处理 · 订阅", purpose: "不带工具读取订阅的新消息。" },
  "processor.extraction": { title: "消息处理 · 线索提取", purpose: "不带工具从消息中提取线索。" },
  "processor.intent_recognition": { title: "消息处理 · 意图识别", purpose: "不带工具对消息意图进行分类。" },
  "processor.leads_backfill": { title: "消息处理 · 线索回溯", purpose: "不带工具从历史消息中回溯线索。" },
  leads_check: { title: "线索核验", purpose: "不带工具复核线索提取的结果。" },
  advisor: {
    title: "顾问",
    purpose: "按任务配置的平台功能（新任务由规划者初始化，用户可在任务 Agents 区覆盖）。此处仅为规划者初始化时看到的全局缺省候选，并非单个任务的生效模型。",
  },
  advice_check: {
    title: "建议核验",
    purpose: "顾问的配套核验（不由规划者初始化；用户可在任务 Agents 区覆盖，未覆盖时使用此处全局缺省，再否则用内置 Sonnet）。",
  },
  outbound_check: { title: "对外动作审查", purpose: "在对外动作发出前进行审查。" },
  memory_draft: { title: "记忆草稿", purpose: "在私密运行中不带工具起草记忆笔记。" },
  memory_retro: { title: "记忆复盘", purpose: "在私密运行中不带工具复盘记忆。" },
};

const FOLLOWS_LABELS: Record<ModelUseFollows, string> = {
  manager: "管家 (manager)",
  previous_session: "旧会话",
  seat: "执行者 / 评审者座位",
  planner: "规划者 (planner)",
  active_profile_catalog: "生效 Profile 模型目录 (background_model)",
};

/** The use row a derived use shows, keyed by the row's data-model-use-id. */
const FOLLOWS_TARGET: Record<ModelUseFollows, string> = {
  manager: "manager",
  previous_session: "manager",
  seat: "worker",
  planner: "planner",
  active_profile_catalog: "manager",
};

const EDIT_REASON_LABELS: Record<string, string> = {
  catalog_bound: "受目录绑定（catalog_bound）：由当前生效 Profile 的 CatalogModel.background_model 决定，不可在此单独切换，请在 Providers / Models 中配置。",
  requires_previous_session_author: "必须由旧会话作者执行（requires_previous_session_author），不可单独切换。",
  follows_other_use: "派生使用点（follows_other_use），不可单独切换。",
};

/** A derived use's badge is an in-page link: scrolling must not change the hash router's route. */
function jumpToUse(targetId: string) {
  document
    .querySelector(`[data-model-use-id="${targetId}"]`)
    ?.scrollIntoView({ block: "center" });
}

const REQUIREMENT_LABELS: Record<string, string> = {
  NO_TOOLS: "需无工具模式",
  RESIDENT_SESSION: "需常驻会话",
  READ_ONLY_ENFORCED: "需强制只读",
  CLI_COMMAND: "需 CLI 启动命令",
  CLAUDE_CODE_SANDBOX: "仅限 Claude Code 沙箱",
  NOT_GATEWAY_TRANSLATED: "禁止网关翻译",
  PLATFORM_TOOLS: "需平台工具模式",
};

const SIDE_EFFECT_LABELS: Record<string, string> = {
  INVALIDATES_SUBSCRIPTIONS: "修改会使已确认订阅失效",
  OPERATOR_ONLY: "仅操作者可改",
  RUNNING_STEPS_KEEP_OLD: "运行中的步骤沿用旧配置",
};

const INCOMPATIBILITY_LABELS: Record<string, string> = {
  runtime_lacks_no_tools: "运行时不支持无工具模式",
  runtime_lacks_resume: "运行时不支持恢复会话",
  runtime_lacks_resident_session: "运行时不支持常驻会话",
  read_only_not_enforced: "运行时无法强制只读",
  runtime_lacks_cli_command: "当前运行模式不提供带工具运行所需的 CLI 启动命令",
  not_claude_code: "仅支持 Claude Code 运行时",
  sandbox_required_runtime_unsupported: "当前要求任务管家沙箱，该运行时无 OS 沙箱",
  gateway_translated: "不支持经本地网关翻译的 Profile",
  runtime_lacks_role_capabilities: "运行时缺少该角色所需能力",
  runtime_excludes_role: "运行时不支持该角色",
  runtime_unknown: "未知运行时",
  binding_invalid: "Profile 绑定配置无效",
  provider_disabled: "Provider 已停用",
  api_key_missing: "Provider 未配置 API Key",
  price_blocks_cap: "模型缺少完整价格，无法执行费用上限",
  restricted_sessions_unsupported: "运行时不支持受限会话（仅平台工具）",
  consult_fork_unsupported: "运行时不支持房间咨询会话分叉",
  side_run_unsupported: "运行时不支持只读旁路回合",
};

const OVERRIDE_LAYERS: readonly {
  key: keyof ModelUseOverrides;
  label: string;
  href: string;
  linkText: string;
}[] = [
  { key: "project", label: "项目覆盖", href: settingsHref("profiles"), linkText: "前往 Agent Profiles 查看项目引用" },
  { key: "task", label: "任务覆盖", href: "#tasks", linkText: "前往任务页" },
  { key: "schedule", label: "定时任务覆盖", href: "#schedules", linkText: "前往定时任务页" },
  { key: "manager", label: "场景管家覆盖", href: settingsHref("managers"), linkText: "前往 Managers 设置" },
  { key: "conversation", label: "对话会话覆盖", href: "#work/manager", linkText: "前往工作台" },
];

/** Roles that have an existing row on Settings → Roles. */
const ROLES_ON_ROLES_PAGE = new Set([
  "manager",
  "planner",
  "worker",
  "reviewer",
  "processor",
  "advisor",
  "advice_check",
  "leads_check",
  "outbound_check",
  "memory_retro",
]);

function isUnconfigured(use: ModelUseItem): boolean {
  return use.no_default && (use.layer === "builtin" || use.layer === null || use.profile === null);
}

function overrideTotal(overrides: ModelUseOverrides): number {
  return overrides.project + overrides.task + overrides.schedule + overrides.manager + overrides.conversation;
}

function problemText(problem: string): string {
  const translated = INCOMPATIBILITY_LABELS[problem];
  if (translated) return `${translated}（${problem}）`;
  // The server can also phrase the check as a sentence ending in one or more typed reason codes.
  const prefix = "the profile is incompatible with this use: ";
  if (problem.startsWith(prefix)) {
    const codes = problem.slice(prefix.length).split(", ");
    if (codes.every((code) => code in INCOMPATIBILITY_LABELS)) {
      return prefix + codes.map((code) => `${INCOMPATIBILITY_LABELS[code]}（${code}）`).join(", ");
    }
  }
  return problem;
}

function groupUses(uses: ModelUseItem[]): { id: string; uses: ModelUseItem[] }[] {
  const buckets = new Map<string, ModelUseItem[]>();
  for (const id of GROUP_ORDER) buckets.set(id, []);
  for (const item of uses) {
    const list = buckets.get(item.group);
    if (list) list.push(item);
    else buckets.set(item.group, [item]);
  }
  const result: { id: string; uses: ModelUseItem[] }[] = [];
  for (const [id, list] of buckets.entries()) {
    if (list.length > 0) result.push({ id, uses: list });
  }
  return result;
}

function SourceLayer({ use, unconfigured }: { use: ModelUseItem; unconfigured: boolean }) {
  if (unconfigured) {
    return <span className="text-warning">无内置默认（未配置）</span>;
  }
  if (use.override_profile_id) {
    return <span className="text-foreground">按使用点固定 (use)</span>;
  }
  if (use.follows === "active_profile_catalog") {
    return (
      <a
        href={settingsHref("providers")}
        className="text-foreground underline decoration-border underline-offset-2 hover:decoration-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
      >
        模型目录项 (CatalogModel.background_model)
      </a>
    );
  }
  if (use.layer === "system") {
    return (
      <a
        href={settingsHref("roles", "shared")}
        className="text-foreground underline decoration-border underline-offset-2 hover:decoration-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
      >
        共享默认 (system)
      </a>
    );
  }
  if (use.layer === "role") {
    if (ROLES_ON_ROLES_PAGE.has(use.role)) {
      return (
        <a
          href={settingsHref("roles", use.role)}
          className="text-foreground underline decoration-border underline-offset-2 hover:decoration-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
        >
          角色设置 (role)
        </a>
      );
    }
    return <span className="text-foreground">角色设置 (role)</span>;
  }
  if (use.layer === "builtin") {
    return <span className="text-muted-foreground">内置默认 (builtin)</span>;
  }
  if (use.follows === "seat") {
    return <span className="text-muted-foreground">{use.profile ? "跟随座位（来源不同）" : "按座位分别解析"}</span>;
  }
  return <span className="text-muted-foreground">未知来源</span>;
}

function FollowsLink({ use }: { use: ModelUseItem }) {
  if (!use.follows) return null;
  const targetId = FOLLOWS_TARGET[use.follows];
  return (
    <button
      type="button"
      data-follows-link={targetId}
      onClick={() => jumpToUse(targetId)}
      className="inline-flex items-center gap-1 rounded-md px-2 py-0.5 text-xs font-medium text-muted-foreground ring-1 ring-inset ring-border transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11"
      aria-label={`跟随 ${FOLLOWS_LABELS[use.follows] ?? use.follows}，跳转到该使用点`}
    >
      <Link2 className="h-3 w-3 shrink-0" aria-hidden="true" />
      跟随 {FOLLOWS_LABELS[use.follows] ?? use.follows}
    </button>
  );
}

function reasonText(reason: string): string {
  return INCOMPATIBILITY_LABELS[reason] ?? reason;
}

function optionLabel(item: ModelUseCompatibleProfile): string {
  const name = item.name || item.profile_id || "未命名 Profile";
  if (item.compatible || item.reasons.length === 0) return name;
  return `${name}（不可选：${item.reasons.map(reasonText).join("、")}）`;
}

type PendingWrite =
  | { kind: "set"; profileId: string; affected: number }
  | { kind: "clear"; affected: number };

/** The selector and reset of one switchable use, plus the acknowledgement step and readback. */
function ModelUseEditor({
  use,
  locked,
  onChanged,
  onForbidden,
}: {
  use: ModelUseItem;
  locked: boolean;
  onChanged: () => void;
  onForbidden: () => void;
}) {
  const selectId = useId();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [pending, setPending] = useState<PendingWrite | null>(null);
  const [notices, setNotices] = useState<ProviderNotice[] | undefined>(undefined);
  const [omitted, setOmitted] = useState(0);

  const disabled = locked || busy;
  const currentProfileId = use.profile?.profile_id ?? "";
  const hasExplicitChoice = use.setting_scope === "use" ? Boolean(use.override_profile_id) : use.layer === "role";

  function handleError(reason: unknown) {
    if (reason instanceof V1Error && reason.status === 403) {
      onForbidden();
      setError(reason.message);
      return;
    }
    setError(reason instanceof Error ? reason.message : String(reason));
  }

  async function applySet(profileId: string, acknowledge = false) {
    setBusy(true);
    setError("");
    try {
      const result = await setModelUse(use.id, profileId, acknowledge);
      if (result.status === "needs_acknowledgement") {
        setPending({ kind: "set", profileId, affected: result.affected_subscriptions });
        return;
      }
      setPending(null);
      setNotices(result.notices);
      setOmitted(result.notices_omitted ?? 0);
      onChanged();
    } catch (reason) {
      handleError(reason);
    } finally {
      setBusy(false);
    }
  }

  async function applyClear(acknowledge = false) {
    setBusy(true);
    setError("");
    try {
      const result = await clearModelUse(use.id, acknowledge);
      if (result.status === "needs_acknowledgement") {
        setPending({ kind: "clear", affected: result.affected_subscriptions });
        return;
      }
      setPending(null);
      setNotices(result.notices);
      setOmitted(result.notices_omitted ?? 0);
      onChanged();
    } catch (reason) {
      handleError(reason);
    } finally {
      setBusy(false);
    }
  }

  async function confirmPending() {
    if (!pending) return;
    if (pending.kind === "set") await applySet(pending.profileId, true);
    else await applyClear(true);
  }

  return (
    <div data-model-use-editor={use.id} className="space-y-2 rounded-md border border-border/80 bg-background/50 px-3.5 py-2.5">
      <div className="flex flex-wrap items-center gap-2">
        <label htmlFor={selectId} className="text-xs font-medium text-muted-foreground">
          {use.group === "platform_feature" ? "全局缺省 Agent Profile" : "切换 Agent Profile"}
        </label>
        <select
          id={selectId}
          data-profile-select={use.id}
          className={cn(
            SELECT,
            "h-8 w-auto min-w-48 max-w-full text-xs pointer-coarse:h-11 pointer-coarse:text-base",
            "disabled:cursor-not-allowed disabled:opacity-50",
          )}
          value={currentProfileId}
          disabled={disabled}
          onChange={(event) => {
            const profileId = event.target.value;
            if (profileId) void applySet(profileId);
          }}
        >
          {currentProfileId === "" && (
            <option value="" disabled>
              选择兼容的 Agent Profile…
            </option>
          )}
          {use.compatible_profiles.map((item, index) => (
            <option
              key={`${item.profile_id || "invalid"}-${index}`}
              value={item.profile_id}
              disabled={!item.compatible}
            >
              {optionLabel(item)}
            </option>
          ))}
        </select>
        {hasExplicitChoice && (
          <Button
            type="button"
            variant="outline"
            size="sm"
            data-reset={use.id}
            disabled={disabled}
            onClick={() => void applyClear()}
          >
            重置为继承
          </Button>
        )}
        {busy && <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" aria-hidden="true" />}
      </div>

      {use.id.startsWith("processor.") && (
        <p
          data-processor-scope-note={use.id}
          className="text-xs text-muted-foreground"
        >
          此 processor 使用点支持独立固定 Profile；重置后会回落继承 processor 角色层或共享默认。
        </p>
      )}

      {pending && (
        <div
          data-ack-panel={use.id}
          role="status"
          className="flex flex-wrap items-center gap-2 rounded-md border border-warning/40 bg-warning/10 px-3 py-2 text-xs text-warning"
        >
          <AlertTriangle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          <span>
            该修改会使 {pending.affected} 个已确认订阅失效，它们需要重新确认后才会按新 Profile 运行。写入尚未发生，确认后才会保存。
          </span>
          <Button
            type="button"
            size="sm"
            data-ack-confirm={use.id}
            disabled={busy}
            onClick={() => void confirmPending()}
          >
            确认修改
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            data-ack-cancel={use.id}
            disabled={busy}
            onClick={() => setPending(null)}
          >
            取消
          </Button>
        </div>
      )}

      {error && (
        <p role="alert" data-write-error={use.id} className="text-xs text-destructive">
          {error}
        </p>
      )}
      <ProviderNotices notices={notices} omitted={omitted} />
    </div>
  );
}

function ModelUseRow({
  use,
  locked,
  crossRuntimeMode,
  onChanged,
  onForbidden,
}: {
  use: ModelUseItem;
  locked: boolean;
  crossRuntimeMode: "allow" | "refuse";
  onChanged: () => void;
  onForbidden: () => void;
}) {
  const baseId = useId();
  const [overridesOpen, setOverridesOpen] = useState(false);
  const [compatOpen, setCompatOpen] = useState(false);

  const copy = USE_COPY[use.id];
  const title = copy?.title ?? use.id;
  const purpose = copy?.purpose ?? use.purpose;
  const unconfigured = isUnconfigured(use);
  const totalOverrides = overrideTotal(use.overrides);
  const compatible = use.compatible_profiles.filter((item) => item.compatible);
  const incompatible = use.compatible_profiles.filter((item) => !item.compatible);
  const plugins = use.profile?.engine_options?.dsh_plugins ?? [];
  const unreadableOptions = use.profile?.engine_options?.unreadable;

  const overridesPanelId = `${baseId}-overrides`;
  const compatPanelId = `${baseId}-compat`;

  return (
    <li data-model-use-id={use.id} className="space-y-3 px-5 py-4">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-sm font-semibold text-foreground">{title}</h3>
            <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs text-muted-foreground">{use.id}</code>
            {use.follows && <FollowsLink use={use} />}
          </div>
          <p className="text-xs text-muted-foreground">
            {purpose}
            {use.id.startsWith("processor.") && <span className="ml-1.5 text-muted-foreground/80">（可按用途独立配置，未固定时回落 processor 角色层）</span>}
            {(use.setting_scope === "follow" || Boolean(use.edit_reason)) && (
              <span className="ml-1.5 text-muted-foreground/80">
                {use.edit_reason && EDIT_REASON_LABELS[use.edit_reason]
                  ? `（${EDIT_REASON_LABELS[use.edit_reason]}）`
                  : "（派生使用点，不可单独配置）"}
              </span>
            )}
            {use.group === "platform_feature" && (
              <span className="ml-1.5">
                <a
                  href="#tasks"
                  data-platform-feature-tasks-link={use.id}
                  className="text-primary underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                >
                  前往任务列表配置任务生效值（Agents 区）→
                </a>
              </span>
            )}
          </p>
        </div>

        <div className="flex shrink-0 flex-wrap items-center gap-1.5">
          {unconfigured ? (
            <Badge variant="warning" className="gap-1">
              <AlertTriangle className="h-3 w-3 shrink-0" aria-hidden="true" />
              未配置，不会运行
            </Badge>
          ) : use.problem ? (
            <Badge variant="destructive" className="gap-1">
              <AlertCircle className="h-3 w-3 shrink-0" aria-hidden="true" />
              不可运行
            </Badge>
          ) : use.profile === null && use.follows === "seat" ? (
            <Badge variant="outline">按座位检查</Badge>
          ) : (
            <Badge variant="success" className="gap-1">
              <CheckCircle2 className="h-3 w-3 shrink-0" aria-hidden="true" />
              静态检查通过
            </Badge>
          )}
        </div>
      </div>

      {/* Effective Profile & Source Layer */}
      <div className="rounded-md border border-border/80 bg-muted/40 px-3.5 py-2.5 text-xs">
        {use.profile ? (
          <div className="space-y-2">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
              <span className="text-muted-foreground">生效 Profile：</span>
              {use.profile.profile_id ? (
                <a
                  href={settingsTargetHash("profile", use.profile.profile_id)}
                  className="font-medium text-foreground underline decoration-border underline-offset-2 hover:decoration-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                >
                  {use.profile.name}
                </a>
              ) : (
                <span className="font-medium text-foreground">{use.profile.name}</span>
              )}
              <span className="text-muted-foreground" aria-hidden="true">·</span>
              <span className="text-muted-foreground">
                运行时 <span className="text-foreground">{use.profile.runtime}</span>
              </span>
              <span className="text-muted-foreground" aria-hidden="true">·</span>
              <span className="min-w-0 break-all text-muted-foreground">
                模型 <code className="font-mono text-foreground">{use.profile.model}</code>
              </span>
              <span className="text-muted-foreground" aria-hidden="true">·</span>
              {use.profile.effort === "off" ? (
                <Badge variant="outline" className="font-mono">推理关闭 (off)</Badge>
              ) : (
                <span className="text-muted-foreground">
                  推理强度 <span className="font-mono text-foreground">{use.profile.effort ?? "默认"}</span>
                </span>
              )}
              <span className="text-muted-foreground" aria-hidden="true">·</span>
              <span className="text-muted-foreground">
                来源：<SourceLayer use={use} unconfigured={unconfigured} />
              </span>
            </div>

            {plugins.length > 0 && (
              <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
                <span className="inline-flex items-center gap-1 text-muted-foreground">
                  <Puzzle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                  DSH 插件：
                </span>
                {plugins.map((plugin) => (
                  <Badge
                    key={plugin.id}
                    variant="outline"
                    className="font-mono"
                    title={`id: ${plugin.id} · fingerprint: ${plugin.fingerprint}`}
                  >
                    {plugin.name}@{plugin.version}
                  </Badge>
                ))}
              </div>
            )}

            {use.fallback && use.fallback.chain.length > 0 && (
              <div data-fallback-chain={use.id} className="flex flex-wrap items-center gap-x-2 gap-y-1">
                <span className="text-muted-foreground">失败时回落（开关：{crossRuntimeMode}）：</span>
                {use.fallback.chain.map((step) => (
                  <span key={step.profile_id} className="text-foreground">
                    → {step.name}（{step.runtime} · {step.provider}）
                  </span>
                ))}
                {use.fallback.code && (
                  <Badge variant="outline" className="border-warning/50 text-warning" title={use.fallback.code}>
                    {crossRuntimeMode === "refuse"
                      ? "跨运行时/提供方回落，将被拒绝 (cross_runtime_fallback)"
                      : "跨运行时/提供方回落 (cross_runtime_fallback)"}
                  </Badge>
                )}
              </div>
            )}

            {unreadableOptions && (
              <p className="flex items-start gap-1.5 text-warning">
                <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                <span>引擎选项无法读取：{unreadableOptions}</span>
              </p>
            )}
          </div>
        ) : (
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-muted-foreground">
            <span>
              {use.follows === "seat"
                ? "跟随执行者 / 评审者座位（两者当前配置不同，按实际座位解析）"
                : "当前无生效 Profile"}
            </span>
            <span aria-hidden="true">·</span>
            <span>
              来源：<SourceLayer use={use} unconfigured={unconfigured} />
            </span>
          </div>
        )}
      </div>

      {use.follows === null && (
        <ModelUseEditor use={use} locked={locked} onChanged={onChanged} onForbidden={onForbidden} />
      )}

      <SettingWarnings warnings={use.warnings ?? []} />

      {/* Prominent no_default + unconfigured warning */}
      {unconfigured && (
        <div
          data-unconfigured-warning="true"
          role="status"
          className="flex items-start gap-2 rounded-md border border-warning/40 bg-warning/10 px-3.5 py-2.5 text-xs text-warning"
        >
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          <div className="min-w-0 space-y-0.5">
            <p className="font-medium">未配置，不会运行：此使用点无内置默认 Profile，必须显式选择兼容的 Agent Profile 才会运行。</p>
            {use.problem && <p className="break-words text-warning/90">{problemText(use.problem)}</p>}
          </div>
        </div>
      )}

      {/* Non-runnable problem callout (when not solely covered by unconfigured warning) */}
      {use.problem && !unconfigured && (
        <div
          data-problem-alert="true"
          role="status"
          className="flex items-start gap-2 rounded-md border border-destructive/40 bg-destructive/10 px-3.5 py-2.5 text-xs text-destructive"
        >
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          <div className="min-w-0 space-y-0.5">
            <p className="font-medium">当前不可运行</p>
            <p className="break-words">{problemText(use.problem)}</p>
          </div>
        </div>
      )}

      {/* Notes: not a problem, but worth knowing (a small max_turns is also a request limit here) */}
      {(use.notes?.length ?? 0) > 0 && (
        <div
          data-use-notes="true"
          role="status"
          className="flex items-start gap-2 rounded-md border border-warning/40 bg-warning/10 px-3.5 py-2.5 text-xs text-warning"
        >
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          <div className="min-w-0 space-y-0.5">
            <p className="font-medium">注意</p>
            {use.notes.map((note) => <p key={note} className="break-words">{note}</p>)}
          </div>
        </div>
      )}

      {/* Constraints & Side effects */}
      {(use.requires.length > 0 || use.side_effects.length > 0) && (
        <div className="flex flex-wrap items-center gap-1.5 text-xs">
          {use.requires.map((req) => (
            <Badge key={req} variant="outline" className="text-xs font-normal">
              {REQUIREMENT_LABELS[req] ?? req}
            </Badge>
          ))}
          {use.side_effects.map((effect) => (
            <Badge
              key={effect}
              variant={effect === "INVALIDATES_SUBSCRIPTIONS" ? "warning" : "outline"}
              className="text-xs font-normal"
            >
              {SIDE_EFFECT_LABELS[effect] ?? effect}
            </Badge>
          ))}
        </div>
      )}

      {/* Expandable disclosures: Overrides & Compatibility */}
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-xs">
        {totalOverrides > 0 ? (
          <button
            type="button"
            data-toggle="overrides"
            aria-expanded={overridesOpen}
            aria-controls={overridesPanelId}
            onClick={() => setOverridesOpen((open) => !open)}
            className="inline-flex items-center gap-1.5 rounded-md px-2 py-1 pointer-coarse:min-h-11 text-xs font-medium text-foreground transition-colors hover:bg-accent focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <ChevronDown
              aria-hidden="true"
              className={cn(
                "h-3.5 w-3.5 shrink-0 text-muted-foreground transition-transform duration-150 motion-reduce:transition-none",
                !overridesOpen && "-rotate-90",
              )}
            />
            另有 {totalOverrides} 处覆盖
          </button>
        ) : (
          <span className="px-1 text-muted-foreground">无其他层覆盖</span>
        )}

        {use.compatible_profiles.length > 0 && (
          <button
            type="button"
            data-toggle="compatibility"
            aria-expanded={compatOpen}
            aria-controls={compatPanelId}
            onClick={() => setCompatOpen((open) => !open)}
            className="inline-flex items-center gap-1.5 rounded-md px-2 py-1 pointer-coarse:min-h-11 text-xs font-medium text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <ChevronDown
              aria-hidden="true"
              className={cn(
                "h-3.5 w-3.5 shrink-0 transition-transform duration-150 motion-reduce:transition-none",
                !compatOpen && "-rotate-90",
              )}
            />
            <span>
              可选 Profile：{compatible.length} 兼容
              {incompatible.length > 0 ? ` · ${incompatible.length} 个不兼容` : " · 全部兼容"}
            </span>
          </button>
        )}
      </div>

      {/* Overrides expanded panel */}
      {totalOverrides > 0 && (
        <div
          id={overridesPanelId}
          data-panel="overrides"
          hidden={!overridesOpen}
          className="rounded-md border border-border bg-background/60 px-3.5 py-2.5 text-xs"
        >
          <ul className="space-y-1.5">
            {OVERRIDE_LAYERS.filter(({ key }) => use.overrides[key] > 0).map(({ key, label, href, linkText }) => (
              <li key={key} className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-muted-foreground">
                  {label}：<span className="font-medium text-foreground tabular-nums">{use.overrides[key]}</span> 处
                </span>
                <a
                  href={href}
                  className="inline-flex items-center gap-1 pointer-coarse:min-h-11 text-primary underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                >
                  {linkText}（{use.overrides[key]}）
                  <ExternalLink className="h-3 w-3 shrink-0" aria-hidden="true" />
                </a>
              </li>
            ))}
          </ul>
        </div>
      )}

      {/* Compatibility expanded panel */}
      {use.compatible_profiles.length > 0 && (
        <div
          id={compatPanelId}
          data-panel="compatibility"
          hidden={!compatOpen}
          className="space-y-2 rounded-md border border-border bg-background/60 px-3.5 py-3 text-xs"
        >
          {compatible.length > 0 && (
            <div className="space-y-1">
              <p className="text-xs font-medium text-muted-foreground">兼容的 Profile（{compatible.length}）</p>
              <ul className="flex flex-wrap gap-1.5">
                {compatible.map((item) => (
                  <li key={`${item.profile_id}-${item.name}`}>
                    <Badge variant="success" className="gap-1 font-normal">
                      <CheckCircle2 className="h-3 w-3 shrink-0" aria-hidden="true" />
                      {item.name}
                    </Badge>
                  </li>
                ))}
              </ul>
            </div>
          )}

          {incompatible.length > 0 && (
            <div className="space-y-1.5">
              <p className="text-xs font-medium text-muted-foreground">不兼容的 Profile（{incompatible.length}，不可选择）</p>
              <ul className="divide-y divide-border/60 rounded-md border border-border/70">
                {incompatible.map((item) => (
                  <li
                    key={`${item.profile_id}-${item.name}`}
                    className="flex flex-col gap-1.5 px-3 py-2 text-muted-foreground opacity-80 sm:flex-row sm:items-center sm:justify-between"
                  >
                    <span className="inline-flex min-w-0 items-center gap-1.5 break-words">
                      <Ban className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                      <span className="font-medium">{item.name || item.profile_id || "未命名 Profile"}</span>
                    </span>
                    <div className="flex flex-wrap items-center gap-1.5">
                      {item.reasons.map((reason) => (
                        <Badge key={reason} variant="outline" className="text-xs font-normal text-muted-foreground">
                          {INCOMPATIBILITY_LABELS[reason] ?? reason}
                        </Badge>
                      ))}
                    </div>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}
    </li>
  );
}

/** Settings → 模型使用: lists every model use point grouped by group and switches the settable ones through
 * model_uses.set / model_uses.clear, reading model_uses.list back after every write. */
export function ModelUsesSection() {
  const [uses, setUses] = useState<ModelUseItem[] | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  // The list says whether its caller holds the operator identity: a non-operator viewer locks on load.
  const [operator, setOperator] = useState<boolean | null>(null);
  // The switch for a fallback that changes the runtime or the provider: absent from an older server (allow).
  const [fallbackMode, setFallbackMode] = useState<"allow" | "refuse">("allow");
  // A 403 operator_only answer on a write locks the controls as well, e.g. when the identity changed after load.
  const [forbidden, setForbidden] = useState(false);

  const reload = useCallback(() => {
    setLoading(true);
    setError("");
    setRevision((value) => value + 1);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void fetchModelUses(controller.signal)
      .then((result) => {
        if (controller.signal.aborted) return;
        setUses(result.uses);
        setOperator(result.operator);
        setFallbackMode(result.cross_runtime_fallback ?? "allow");
        setError("");
      })
      .catch((reason: unknown) => {
        if (controller.signal.aborted) return;
        setError(reason instanceof Error ? reason.message : String(reason));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [revision]);

  if (loading && !uses) {
    return (
      <div role="status" aria-label="正在读取模型使用" className="flex h-32 items-center justify-center gap-2 text-sm text-muted-foreground">
        <Loader2 className="h-5 w-5 animate-spin" aria-hidden="true" />
        <span>正在读取模型使用…</span>
      </div>
    );
  }

  if (error && !uses) {
    return (
      <div role="alert" className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-destructive/50 bg-destructive/10 px-5 py-4 text-sm text-destructive">
        <span>无法读取模型使用列表：{error}</span>
        <Button type="button" variant="outline" size="sm" onClick={reload}>
          重试
        </Button>
      </div>
    );
  }

  const items = uses ?? [];
  if (items.length === 0) {
    return (
      <Card className="px-5 py-6 text-sm text-muted-foreground">
        未找到任何模型使用点。
      </Card>
    );
  }

  const groups = groupUses(items);
  const attentionCount = items.filter((item) => item.problem !== null || isUnconfigured(item)).length;
  const operatorOnlyUse = items.find((item) => item.side_effects.includes("OPERATOR_ONLY"));
  // The list's operator flag locks on load; a write-time 403 keeps the same locked state as a fallback.
  const locked = operator === false || forbidden;

  return (
    <div className="max-w-5xl space-y-5">
      <ModelModes uses={items} revision={revision} locked={locked} onApplied={reload} />
      <div className="flex flex-col gap-3 rounded-lg border border-border bg-card px-5 py-3.5 sm:flex-row sm:items-center sm:justify-between">
        <div className="min-w-0 space-y-1 text-xs">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-medium text-foreground tabular-nums">共 {items.length} 处模型使用点</span>
            {attentionCount > 0 && (
              <Badge variant="warning" className="gap-1 tabular-nums">
                <AlertTriangle className="h-3 w-3 shrink-0" aria-hidden="true" />
                {attentionCount} 处当前不可运行或未配置
              </Badge>
            )}
          </div>
          <p className="text-muted-foreground">
            每个非派生使用点可在行内切换兼容的 Agent Profile，派生使用点跟随其目标、不单独配置。静态检查覆盖 Profile 能力、API Key 是否已存、网关翻译与费用上限要求；不含本机登录状态、CLI 是否安装与角色启用开关。
          </p>
        </div>
        <Button type="button" variant="outline" size="sm" onClick={reload} disabled={loading} className="shrink-0 self-start sm:self-center">
          <RefreshCw className={cn("h-3.5 w-3.5", loading && "animate-spin")} aria-hidden="true" />
          刷新
        </Button>
      </div>

      {error && (
        <div role="alert" className="rounded-lg border border-destructive/50 bg-destructive/10 px-4 py-3 text-xs text-destructive">
          刷新失败（当前展示上次读取结果）：{error}
        </div>
      )}

      {locked && (
        <div
          role="alert"
          data-forbidden-notice="true"
          className="rounded-lg border border-destructive/50 bg-destructive/10 px-4 py-3 text-xs text-destructive"
        >
          当前身份不是操作者，模型使用点的切换与重置已停用；列表仍可只读查看。
        </div>
      )}
      {operatorOnlyUse && (
        <p data-operator-only-notice={operatorOnlyUse.id} className="rounded-lg border border-border bg-muted/40 px-4 py-2.5 text-xs text-muted-foreground">
          「{USE_COPY[operatorOnlyUse.id]?.title ?? operatorOnlyUse.id}」（<code className="font-mono">{operatorOnlyUse.id}</code>）仅操作者可修改；非操作者访问时本页全部写入控件停用，对该行的写入还会返回 operator_only。
        </p>
      )}

      {groups.map((group) => {
        const meta = GROUP_LABELS[group.id];
        return (
          <section key={group.id} data-model-use-group={group.id}>
            <Card>
              <CardHeader className="border-b border-border py-3.5">
                <div className="flex flex-wrap items-baseline justify-between gap-2">
                  <h2 className="text-sm font-semibold text-foreground">
                    {meta?.title ?? group.id}
                    <span className="ml-2 text-xs font-normal text-muted-foreground tabular-nums">
                      ({group.uses.length})
                    </span>
                  </h2>
                  {meta?.hint && <p className="text-xs text-muted-foreground">{meta.hint}</p>}
                </div>
              </CardHeader>
              <ul className="divide-y divide-border">
                {group.uses.map((item) => (
                  <ModelUseRow
                    key={item.id}
                    use={item}
                    locked={locked}
                    crossRuntimeMode={fallbackMode}
                    onChanged={reload}
                    onForbidden={() => setForbidden(true)}
                  />
                ))}
              </ul>
            </Card>
          </section>
        );
      })}
    </div>
  );
}
