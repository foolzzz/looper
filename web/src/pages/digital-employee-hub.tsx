import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import {
  Archive,
  BellOff,
  BookMarked,
  Check,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  Eye,
  FileCode2,
  Filter,
  Layers,
  Lightbulb,
  Loader2,
  Pencil,
  Plug,
  RefreshCw,
  RotateCcw,
  Sliders,
  Sparkles,
  Trash2,
  X,
} from "lucide-react";
import { CatalogCard } from "@/components/catalog-card";
import { BotQuickOnboardingModal } from "@/components/bot-quick-onboarding-modal";
import { ConfirmDialog } from "@/components/confirm-dialog";
import {
  DigitalEmployeeBindingsPanel,
  DigitalEmployeeConfigPanel,
} from "@/components/digital-employee-config-panel";
import {
  DigitalEmployeeRosterPane,
  ORCHESTRATION_ITEMS,
  formatEmployeeDisplayName,
  type OrchestrationTabId,
} from "@/components/digital-employee-roster-pane";
import { DigitalEmployeeSoulView } from "@/components/digital-employee-soul-view";
import { DigitalEmployeeStudio } from "@/components/digital-employee-studio";
import { IntentRulesSettings } from "@/components/intent-rules-settings";
import {
  ExampleManager,
  ManagerConsolidationPanel,
  ManagerForm,
} from "@/components/managers-settings";
import { ProactiveGovernanceCard } from "@/components/proactive-governance-card";
import { PromptDietWizard } from "@/components/prompt-diet-wizard";
import { RolesSection } from "@/components/role-settings";
import { WorkflowsSection } from "@/components/workflows";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { DEFAULT_DIGITAL_EMPLOYEE_NAME } from "@/components/work-agent-sessions";
import {
  deleteManager,
  fetchManagerPersona,
  fetchManagers,
  updateManager,
  updateManagerPersona,
  type ManagerInfo,
} from "@/lib/api";
import {
  decideLearningProposal,
  listEntityWatches,
  listLearningProposals,
  listPlaybooks,
  type LearningProposalRecord,
  type LearningTargetKind,
} from "@/lib/api-digital-employees";
import { fetchOnboardingSettings } from "@/lib/api-chat-onboarding";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";
import { callV1, confirmV1, type V1PendingConfirmation } from "@/lib/v1";

type EmployeeScopedTab = "studio" | "config" | "bindings" | "soul";
type HubTab = EmployeeScopedTab | OrchestrationTabId;
const ORCHESTRATION_TAB_SET = new Set<string>(["roles", "workflows", "catalog", "governance", "intents"]);
function isOrchestrationTab(tab: HubTab): tab is OrchestrationTabId {
  return ORCHESTRATION_TAB_SET.has(tab);
}

interface TriageSettingsView {
  enabled: boolean;
  max_turns_per_day: number;
}

interface ProactiveDeliveryView {
  enabled: boolean;
}

interface EmployeeSummaryCounts {
  activePlaybooks: number | null;
  activeWatches: number | null;
  pendingProposals: number | null;
}

/** Normalize partial manager rows (e.g. lightweight test stubs) into a complete ManagerInfo. */
function normalizeManager(raw: Partial<ManagerInfo> & { id: string; name?: string }): ManagerInfo {
  const builtin = raw.builtin ?? raw.id === "manager";
  return {
    id: raw.id,
    name: raw.name ?? (builtin ? DEFAULT_DIGITAL_EMPLOYEE_NAME : raw.id),
    description: raw.description ?? "",
    system_prompt: raw.system_prompt ?? "",
    profile_id: raw.profile_id ?? null,
    profile_name: raw.profile_name ?? null,
    tools: raw.tools ?? (builtin ? "all" : "tasks"),
    task_scope: raw.task_scope ?? (builtin ? "all" : "own"),
    scope_project_ids: raw.scope_project_ids ?? [],
    task_policy: raw.task_policy ?? "free",
    enabled: raw.enabled ?? true,
    archived: Boolean(raw.archived),
    builtin,
    revision: raw.revision ?? 0,
    idle_timeout_seconds: raw.idle_timeout_seconds ?? 1800,
    routing_aliases: raw.routing_aliases ?? [],
    routing_hint: raw.routing_hint ?? "",
    routing_mode: raw.routing_mode ?? (builtin ? "global" : "explicit_only"),
    access_scope: raw.access_scope ?? "operator_only",
    default_scope_id: raw.default_scope_id ?? null,
    routing_priority: raw.routing_priority ?? 100,
    templates: raw.templates ?? [],
    state: raw.state ?? { running: false, busy: false, healthy: true, sync: "ok", sync_error: "" },
    spend: raw.spend ?? { today_usd: 0, last_7d_usd: 0, runs_today: 0 },
    created_at: raw.created_at ?? "",
    updated_at: raw.updated_at ?? "",
  };
}

const DEFAULT_FALLBACK_MANAGER: ManagerInfo = normalizeManager({
  id: "manager",
  name: DEFAULT_DIGITAL_EMPLOYEE_NAME,
  builtin: true,
  enabled: true,
});

function targetKindBadgeLabel(
  kind: LearningTargetKind,
  tx: (zh: string, en: string) => string,
): string {
  switch (kind) {
    case "playbook":
      return tx("职责手册", "Playbook");
    case "knowledge_note":
      return tx("记忆笔记", "Memory");
    case "routing_rule":
      return tx("路由规则", "Rule");
    default:
      return String(kind);
  }
}

function diffLineClassName(line: string, isUnifiedDiff: boolean): string {
  if (!isUnifiedDiff) {
    return "text-foreground/90";
  }
  if (line.startsWith("@@")) {
    return "bg-muted/80 font-semibold text-muted-foreground";
  }
  if (line.startsWith("+++") || line.startsWith("---")) {
    return "text-muted-foreground";
  }
  if (line.startsWith("+")) {
    return "bg-success/15 text-success";
  }
  if (line.startsWith("-")) {
    return "bg-destructive/15 text-destructive";
  }
  return "text-foreground/85";
}

function PendingLearningProposalsBanner({
  proposals,
  onDecided,
}: {
  proposals: LearningProposalRecord[];
  onDecided: () => Promise<void> | void;
}) {
  const { tx } = useWorkLocale();
  const [expanded, setExpanded] = useState(true);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  if (proposals.length === 0) return null;

  const handleDecision = async (proposal: LearningProposalRecord, decision: "approve" | "reject") => {
    setBusyId(proposal.proposal_id);
    setError("");
    setNotice("");
    try {
      const res = await decideLearningProposal({
        proposal_id: proposal.proposal_id,
        decision,
      });
      if (decision === "approve") {
        if (res.applied_playbook) {
          setNotice(
            tx(
              `已批准并生效职责手册「${res.applied_playbook.slug}」（v${res.applied_playbook.version}）。`,
              `Approved & applied Playbook "${res.applied_playbook.slug}" (v${res.applied_playbook.version}).`,
            ),
          );
        } else {
          setNotice(
            tx(
              `已批准学习提案「${proposal.title}」。`,
              `Approved learning proposal "${proposal.title}".`,
            ),
          );
        }
      } else {
        setNotice(
          tx(
            `已驳回学习提案「${proposal.title}」。`,
            `Rejected learning proposal "${proposal.title}".`,
          ),
        );
      }
      await onDecided();
    } catch (caught) {
      setError(errorText(caught));
    } finally {
      setBusyId(null);
    }
  };

  return (
    <Card
      data-learning-diff-banner=""
      className="min-w-0 space-y-3 border-warning/40 bg-warning/5 p-4"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <button
          type="button"
          data-learning-diff-toggle=""
          aria-expanded={expanded}
          onClick={() => setExpanded((prev) => !prev)}
          className="inline-flex min-w-0 items-center gap-2 text-left text-sm font-semibold text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          {expanded ? (
            <ChevronDown className="h-4 w-4 shrink-0 text-warning" aria-hidden="true" />
          ) : (
            <ChevronRight className="h-4 w-4 shrink-0 text-warning" aria-hidden="true" />
          )}
          <Lightbulb className="h-4 w-4 shrink-0 text-warning" aria-hidden="true" />
          <span>
            {tx(
              `待确认纠偏学习提案 (${proposals.length})`,
              `Pending Learning Proposals (${proposals.length})`,
            )}
          </span>
        </button>
        <Badge variant="warning" className="tabular-nums">
          {tx("需人工 Diff 审阅", "Diff Review Required")}
        </Badge>
      </div>

      {error && (
        <div
          role="alert"
          className="flex items-start justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
        >
          <span className="min-w-0 break-words">{error}</span>
          <button
            type="button"
            onClick={() => setError("")}
            aria-label={tx("关闭错误提示", "Dismiss error")}
            className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded text-destructive transition-colors hover:bg-destructive/15 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      )}
      {notice && (
        <p role="status" className="text-xs text-muted-foreground">
          {notice}
        </p>
      )}

      {expanded && (
        <ul className="space-y-3">
          {proposals.map((proposal) => {
            const hasDiff = Boolean(proposal.proposed_diff && proposal.proposed_diff.trim().length > 0);
            const rawPreview = hasDiff ? proposal.proposed_diff : (proposal.proposed_content || "");
            const lines = rawPreview ? rawPreview.replace(/\r\n/g, "\n").split("\n") : [];
            const isBusy = busyId !== null;
            return (
              <li
                key={proposal.proposal_id}
                data-learning-proposal-card={proposal.proposal_id}
                className="space-y-2 rounded-md border border-border bg-background p-3"
              >
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="min-w-0 space-y-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="text-sm font-medium text-foreground">{proposal.title}</span>
                      <Badge variant="outline" data-proposal-target-badge="">
                        {targetKindBadgeLabel(proposal.target_kind, tx)}
                      </Badge>
                      {proposal.target_ref && (
                        <code className="rounded bg-muted px-1.5 py-0.5 text-[11px] text-muted-foreground">
                          {proposal.target_ref}
                        </code>
                      )}
                      {proposal.base_sha256 && (
                        <code className="text-[11px] text-muted-foreground">
                          base: {proposal.base_sha256.slice(0, 10)}
                        </code>
                      )}
                    </div>
                    {proposal.rationale && (
                      <p className="text-xs text-muted-foreground">{proposal.rationale}</p>
                    )}
                  </div>
                  <div className="flex shrink-0 flex-wrap items-center gap-1.5">
                    <Button
                      type="button"
                      size="sm"
                      data-proposal-approve={proposal.proposal_id}
                      disabled={isBusy}
                      onClick={() => void handleDecision(proposal, "approve")}
                    >
                      {busyId === proposal.proposal_id ? (
                        <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                      ) : (
                        <Check className="h-3.5 w-3.5" aria-hidden="true" />
                      )}
                      {tx("批准生效", "Approve & Apply")}
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      data-proposal-reject={proposal.proposal_id}
                      disabled={isBusy}
                      onClick={() => void handleDecision(proposal, "reject")}
                    >
                      <X className="h-3.5 w-3.5" aria-hidden="true" />
                      {tx("驳回", "Reject")}
                    </Button>
                  </div>
                </div>

                {lines.length > 0 && (
                  <pre
                    data-proposal-diff-viewer={proposal.proposal_id}
                    className="max-h-56 overflow-auto rounded-md border border-border/70 bg-muted/30 p-2 font-mono text-[11px] leading-relaxed"
                  >
                    {lines.map((line, index) => (
                      <span
                        key={index}
                        data-diff-line-kind={
                          !hasDiff
                            ? "preview"
                            : line.startsWith("@@")
                              ? "hunk"
                              : line.startsWith("+") && !line.startsWith("+++")
                                ? "add"
                                : line.startsWith("-") && !line.startsWith("---")
                                  ? "del"
                                  : "ctx"
                        }
                        className={cn("block whitespace-pre-wrap px-1", diffLineClassName(line, hasDiff))}
                      >
                        {line || " "}
                      </span>
                    ))}
                  </pre>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </Card>
  );
}

/** Inline Event Triage governance card wired to /api/v1/triage_settings/{get,update}. */
function EventTriageCard({
  settings,
  loading,
  loadError,
  onUpdated,
}: {
  settings: TriageSettingsView | null;
  loading: boolean;
  loadError: string;
  onUpdated: (next: TriageSettingsView) => void;
}) {
  const id = useId();
  const { tx } = useWorkLocale();
  const [maxTurnsDraft, setMaxTurnsDraft] = useState(String(settings?.max_turns_per_day ?? 12));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [pendingConfirm, setPendingConfirm] = useState<V1PendingConfirmation | null>(null);

  useEffect(() => {
    if (settings && typeof settings.max_turns_per_day === "number") {
      setMaxTurnsDraft(String(settings.max_turns_per_day));
    }
  }, [settings?.max_turns_per_day]);

  const submitUpdate = async (
    payload: { enabled?: boolean; max_turns_per_day?: number },
    successMessage: string,
  ) => {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const value = await callV1<TriageSettingsView>("/api/v1/triage_settings/update", payload);
      if ("status" in value) {
        setPendingConfirm(value);
      } else {
        onUpdated(value);
        setMaxTurnsDraft(String(value.max_turns_per_day));
        setNotice(successMessage);
      }
    } catch (caught) {
      setError(errorText(caught));
    } finally {
      setBusy(false);
    }
  };

  const handleToggleEnabled = (nextEnabled: boolean) => {
    void submitUpdate(
      { enabled: nextEnabled },
      nextEnabled
        ? tx("事件分诊已开启。", "Event triage enabled.")
        : tx("事件分诊已关闭。", "Event triage disabled."),
    );
  };

  const handleSaveMaxTurns = (event: React.FormEvent) => {
    event.preventDefault();
    const parsed = Number(maxTurnsDraft.trim());
    if (!Number.isInteger(parsed) || parsed < 1 || parsed > 100) {
      setError(tx("每日分诊轮次上限必须是 1 到 100 的整数。", "Daily max triage turns must be an integer from 1 to 100."));
      return;
    }
    void submitUpdate(
      { max_turns_per_day: parsed },
      tx(`已更新每日分诊轮次上限为 ${parsed}。`, `Updated daily triage turn cap to ${parsed}.`),
    );
  };

  const handleConfirmPending = async () => {
    if (!pendingConfirm) return;
    setBusy(true);
    setError("");
    try {
      const value = await confirmV1<TriageSettingsView>(pendingConfirm.confirmation_id, pendingConfirm.session);
      if ("status" in value) {
        setPendingConfirm(value);
      } else {
        onUpdated(value);
        setMaxTurnsDraft(String(value.max_turns_per_day));
        setPendingConfirm(null);
        setNotice(tx("事件分诊设置已生效。", "Event triage settings updated."));
      }
    } catch (caught) {
      setError(errorText(caught));
      setPendingConfirm(null);
    } finally {
      setBusy(false);
    }
  };

  const enabled = settings?.enabled === true;

  return (
    <Card className="min-w-0 space-y-4 p-5" data-event-triage-card="">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <Filter className="h-4 w-4 text-primary" aria-hidden="true" />
            <h2 className="text-base font-semibold">{tx("事件分诊", "Event Triage")}</h2>
            {settings ? (
              <Badge variant={enabled ? "success" : "outline"}>
                {enabled ? tx("已开启", "Enabled") : tx("已关闭", "Disabled")}
              </Badge>
            ) : (
              <Badge variant="outline">{loading ? tx("读取中…", "Loading…") : tx("不可用", "Unavailable")}</Badge>
            )}
          </div>
          <p className="text-xs text-muted-foreground">
            {tx(
              "控制已确认的事件分诊订阅是否运行并唤醒 Bot 处理重要事件；超出每日轮次上限的事件自动沉淀至晨报汇总。",
              "Controls whether confirmed triage subscriptions run and wake the Bot on important events; events beyond the daily turn cap fold into the morning brief.",
            )}
          </p>
        </div>
      </div>

      {loadError && !settings && (
        <p role="alert" className="break-words text-xs text-destructive">
          {loadError}
        </p>
      )}

      <div className="flex flex-wrap items-center justify-between gap-4 rounded-md border border-border bg-muted/20 p-3">
        <div className="flex min-h-11 items-center gap-3 text-sm">
          <Switch
            label={tx("启用事件分诊", "Enable event triage")}
            checked={enabled}
            disabled={busy || loading || !settings}
            onChange={handleToggleEnabled}
          />
          <div>
            <p className="text-sm font-medium text-foreground">
              {tx("启用事件分诊（Event Triage）", "Enable Event Triage")}
            </p>
            <p className="text-xs text-muted-foreground">
              {enabled
                ? tx("重要订阅事件将实时进入 Bot 分诊流程。", "Important subscription events are routed to live triage.")
                : tx("关闭状态下仅保留配置，不触发自动分诊。", "Disabled: subscriptions stay idle and trigger no triage turns.")}
            </p>
          </div>
        </div>

        <form noValidate className="flex flex-wrap items-end gap-2" onSubmit={handleSaveMaxTurns}>
          <div className="w-36 space-y-1">
            <label htmlFor={`${id}-triage-cap`} className="block text-xs font-medium text-muted-foreground">
              {tx("每日最大分诊轮次", "Max turns / day")}
            </label>
            <Input
              id={`${id}-triage-cap`}
              type="number"
              inputMode="numeric"
              min={1}
              max={100}
              value={maxTurnsDraft}
              disabled={busy || loading || !settings}
              onChange={(event) => setMaxTurnsDraft(event.target.value)}
            />
          </div>
          <Button
            type="submit"
            size="sm"
            variant="outline"
            disabled={busy || loading || !settings}
          >
            {busy && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
            {tx("保存上限", "Save cap")}
          </Button>
        </form>
      </div>

      {error && <p role="alert" className="break-words text-sm text-destructive">{error}</p>}
      {notice && <p role="status" className="text-sm text-muted-foreground">{notice}</p>}

      {pendingConfirm && (
        <ConfirmDialog
          title={tx("确认变更事件分诊设置", "Confirm Event Triage Change")}
          onClose={() => {
            if (!busy) setPendingConfirm(null);
          }}
        >
          <div className="space-y-3 text-xs">
            <p className="break-words text-muted-foreground">{pendingConfirm.impact}</p>
            <div className="flex flex-wrap gap-2 pt-1">
              <Button type="button" disabled={busy} onClick={() => void handleConfirmPending()}>
                {busy && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
                {tx("确认生效", "Confirm")}
              </Button>
              <Button
                type="button"
                variant="outline"
                disabled={busy}
                onClick={() => setPendingConfirm(null)}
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

function hubTabFromSub(sub?: string): HubTab {
  const first = (sub ?? "").split("/")[0]?.split("?")[0]?.trim();
  if (first === "governance") return "governance";
  if (first === "intents") return "intents";
  if (first === "roles") return "roles";
  if (first === "workflows") return "workflows";
  if (first === "catalog") return "catalog";
  if (first === "config") return "config";
  if (first === "bindings") return "bindings";
  if (first === "soul") return "soul";
  return "studio";
}

function innerSubFromSub(sub?: string): string {
  const clean = (sub ?? "").split("?")[0];
  const parts = clean.split("/");
  return parts.length > 1 ? parts.slice(1).join("/") : "";
}

function managerFromQuery(sub?: string, query?: string): string | null {
  const rawQuery = query || (sub && sub.includes("?") ? sub.slice(sub.indexOf("?") + 1) : "");
  if (!rawQuery) return null;
  const val = new URLSearchParams(rawQuery).get("manager")?.trim();
  return val || null;
}

/** Top-level Digital Employee Command Center rendered at #employee[/config|/bindings|/soul|/governance|/intents]. */
export function DigitalEmployeeHubPage({
  sub = "",
  query = "",
  onNavigate,
}: {
  sub?: string;
  query?: string;
  onNavigate?: (sub: string, query?: string, replace?: boolean) => void;
} = {}) {
  const { locale, tx } = useWorkLocale();
  const [managers, setManagers] = useState<ManagerInfo[]>([DEFAULT_FALLBACK_MANAGER]);
  const [localSelectedId, setLocalSelectedId] = useState(() => managerFromQuery(sub, query) ?? "manager");
  const [localTab, setLocalTab] = useState<HubTab>(() => hubTabFromSub(sub));
  const [lastEmployeeTab, setLastEmployeeTab] = useState<EmployeeScopedTab>("studio");
  const [lastConfigTab, setLastConfigTab] = useState<Exclude<EmployeeScopedTab, "soul">>("studio");
  const [creatingNew, setCreatingNew] = useState(false);
  const [chatOnboardingEnabled, setChatOnboardingEnabled] = useState(false);
  const [useAdvancedCreateForm, setUseAdvancedCreateForm] = useState(false);
  const [consolidating, setConsolidating] = useState(false);

  useEffect(() => {
    if (!creatingNew) {
      setUseAdvancedCreateForm(false);
      return;
    }
    const ctrl = new AbortController();
    let alive = true;
    void fetchOnboardingSettings(ctrl.signal)
      .then((flags) => {
        if (alive) setChatOnboardingEnabled(Boolean(flags.chat_onboarding_enabled));
      })
      .catch(() => {
        if (alive) setChatOnboardingEnabled(false);
      });
    return () => {
      alive = false;
      ctrl.abort();
    };
  }, [creatingNew]);
  const [exampleKey, setExampleKey] = useState(0);
  const [focusSection, setFocusSection] = useState<string | null>(null);
  const [focusStudioTab, setFocusStudioTab] = useState<"playbooks" | "watches" | null>(null);
  const [focusStudioNonce, setFocusStudioNonce] = useState(0);
  const [showDietPanel, setShowDietPanel] = useState(false);

  const activeTab: HubTab = onNavigate ? hubTabFromSub(sub) : localTab;
  const innerSub = innerSubFromSub(sub);
  const selectedId = onNavigate ? (managerFromQuery(sub, query) ?? "manager") : localSelectedId;

  useEffect(() => {
    const qMgr = managerFromQuery(sub, query);
    if (onNavigate) {
      setLocalSelectedId(qMgr ?? "manager");
    } else if (qMgr) {
      setLocalSelectedId(qMgr);
    }
  }, [sub, query, onNavigate]);

  useEffect(() => {
    if (!isOrchestrationTab(activeTab)) {
      setLastEmployeeTab(activeTab);
      if (activeTab !== "soul") {
        setLastConfigTab(activeTab);
      }
    }
  }, [activeTab]);

  const selectTab = useCallback(
    (nextTab: HubTab) => {
      setCreatingNew(false);
      setConsolidating(false);
      setLocalTab(nextTab);
      if (onNavigate) {
        const nextSub = nextTab === "studio" ? "" : nextTab;
        const nextQuery =
          !isOrchestrationTab(nextTab) && selectedId !== "manager"
            ? `manager=${encodeURIComponent(selectedId)}`
            : "";
        onNavigate(nextSub, nextQuery);
      }
    },
    [onNavigate, selectedId],
  );

  const selectEmployee = useCallback(
    (nextId: string) => {
      setCreatingNew(false);
      setConsolidating(false);
      setFocusSection(null);
      setShowDietPanel(false);
      setLocalSelectedId(nextId);
      const targetTab: EmployeeScopedTab = isOrchestrationTab(activeTab) ? lastEmployeeTab : activeTab;
      if (isOrchestrationTab(activeTab)) {
        setLocalTab(targetTab);
      }
      if (onNavigate) {
        const nextSub = targetTab === "studio" ? "" : targetTab;
        const nextQuery = nextId !== "manager" ? `manager=${encodeURIComponent(nextId)}` : "";
        onNavigate(nextSub, nextQuery, !isOrchestrationTab(activeTab));
      }
    },
    [onNavigate, activeTab, lastEmployeeTab],
  );

  const [counts, setCounts] = useState<EmployeeSummaryCounts>({
    activePlaybooks: null,
    activeWatches: null,
    pendingProposals: null,
  });
  const [pendingProposalsList, setPendingProposalsList] = useState<LearningProposalRecord[]>([]);
  const [studioRefreshToken, setStudioRefreshToken] = useState(0);
  const [delivery, setDelivery] = useState<ProactiveDeliveryView | null>(null);
  const [triage, setTriage] = useState<TriageSettingsView | null>(null);
  const [triageLoading, setTriageLoading] = useState(true);
  const [triageLoadError, setTriageLoadError] = useState("");
  const [summaryRefreshing, setSummaryRefreshing] = useState(false);

  const loadManagers = useCallback(async (signal?: AbortSignal) => {
    try {
      const list = await fetchManagers();
      if (signal?.aborted || !Array.isArray(list) || list.length === 0) return;
      const normalized = list.map((item) => normalizeManager(item));
      setManagers(normalized);
      setLocalSelectedId((prev) =>
        normalized.some((item) => item.id === prev) ? prev : normalized[0].id,
      );
    } catch {
      // Fallback default manager remains selectable.
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void loadManagers(controller.signal);
    return () => controller.abort();
  }, [loadManagers]);

  const loadGovernanceStatus = useCallback(async (signal?: AbortSignal) => {
    setTriageLoading(true);
    setTriageLoadError("");
    const [deliveryRes, triageRes] = await Promise.allSettled([
      callV1<ProactiveDeliveryView>("/api/v1/proactive_delivery/get", {}, { signal }),
      callV1<TriageSettingsView>("/api/v1/triage_settings/get", {}, { signal }),
    ]);
    if (signal?.aborted) return;
    if (deliveryRes.status === "fulfilled" && !("status" in deliveryRes.value)) {
      setDelivery(deliveryRes.value);
    } else {
      setDelivery(null);
    }
    if (triageRes.status === "fulfilled" && !("status" in triageRes.value)) {
      setTriage(triageRes.value);
    } else {
      setTriage(null);
      if (triageRes.status === "rejected") {
        setTriageLoadError(errorText(triageRes.reason));
      }
    }
    setTriageLoading(false);
  }, []);

  const loadEmployeeCounts = useCallback(async (managerId: string, signal?: AbortSignal) => {
    const [pbsRes, wtsRes, propsRes] = await Promise.allSettled([
      listPlaybooks(managerId, signal),
      listEntityWatches(managerId, signal),
      listLearningProposals(managerId, signal, { limit: 100 }),
    ]);
    if (signal?.aborted) return;
    const pendingList =
      propsRes.status === "fulfilled"
        ? propsRes.value.filter((p) => p.status === "pending")
        : [];
    setPendingProposalsList(pendingList);
    setCounts({
      activePlaybooks: pbsRes.status === "fulfilled" ? pbsRes.value.filter((pb) => pb.enabled).length : null,
      activeWatches: wtsRes.status === "fulfilled" ? wtsRes.value.filter((w) => w.state !== "resolved").length : null,
      pendingProposals: propsRes.status === "fulfilled" ? pendingList.length : null,
    });
  }, []);

  useEffect(() => {
    if (activeTab !== "governance") return;
    const controller = new AbortController();
    void loadGovernanceStatus(controller.signal);
    return () => controller.abort();
  }, [activeTab, loadGovernanceStatus]);

  useEffect(() => {
    const controller = new AbortController();
    setPendingProposalsList([]);
    setCounts({ activePlaybooks: null, activeWatches: null, pendingProposals: null });
    void loadEmployeeCounts(selectedId, controller.signal);
    return () => controller.abort();
  }, [selectedId, loadEmployeeCounts]);

  const refreshAll = useCallback(async () => {
    setSummaryRefreshing(true);
    try {
      const tasks: Promise<unknown>[] = [
        loadManagers(),
        loadEmployeeCounts(selectedId),
      ];
      if (activeTab === "governance") {
        tasks.push(loadGovernanceStatus());
      }
      await Promise.all(tasks);
      setStudioRefreshToken((n) => n + 1);
    } finally {
      setSummaryRefreshing(false);
    }
  }, [activeTab, loadManagers, loadEmployeeCounts, loadGovernanceStatus, selectedId]);

  const selectedManager = useMemo(
    () => managers.find((item) => item.id === selectedId) ?? managers[0] ?? DEFAULT_FALLBACK_MANAGER,
    [managers, selectedId],
  );
  const selectedName = formatEmployeeDisplayName(selectedManager, locale);

  const [headerRenaming, setHeaderRenaming] = useState(false);
  const [headerNameDraft, setHeaderNameDraft] = useState("");
  const [lifecycleBusy, setLifecycleBusy] = useState(false);
  const [lifecycleError, setLifecycleError] = useState("");
  const [deleteTarget, setDeleteTarget] = useState<ManagerInfo | null>(null);
  const headerRenameInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    setHeaderRenaming(false);
    setLifecycleError("");
  }, [selectedManager.id]);

  useEffect(() => {
    if (headerRenaming) {
      headerRenameInputRef.current?.focus();
      headerRenameInputRef.current?.select();
    }
  }, [headerRenaming]);

  const handleRenameEmployee = useCallback(
    async (target: ManagerInfo, nextName: string) => {
      const trimmed = nextName.trim();
      if (!trimmed) return;
      setLifecycleBusy(true);
      setLifecycleError("");
      try {
        await updateManager(target.id, { name: trimmed });
        if (target.id === "manager") {
          try {
            const persona = await fetchManagerPersona();
            if (persona.name?.trim()) {
              await updateManagerPersona({ ...persona, name: trimmed.slice(0, 20) });
            }
          } catch {
            // Persona sync is best-effort; manager name is already saved.
          }
        }
        await loadManagers();
        setStudioRefreshToken((n) => n + 1);
      } catch (err) {
        setLifecycleError(errorText(err));
        throw err;
      } finally {
        setLifecycleBusy(false);
      }
    },
    [loadManagers],
  );

  const handleToggleArchiveEmployee = useCallback(
    async (target: ManagerInfo, archived: boolean) => {
      setLifecycleBusy(true);
      setLifecycleError("");
      try {
        await updateManager(target.id, { archived });
        await loadManagers();
        setStudioRefreshToken((n) => n + 1);
      } catch (err) {
        setLifecycleError(errorText(err));
      } finally {
        setLifecycleBusy(false);
      }
    },
    [loadManagers],
  );

  const handleConfirmDeleteEmployee = useCallback(async () => {
    if (!deleteTarget) return;
    setLifecycleBusy(true);
    setLifecycleError("");
    try {
      await deleteManager(deleteTarget.id, { reassign_dependents: !deleteTarget.enabled });
      const deletedId = deleteTarget.id;
      setDeleteTarget(null);
      await loadManagers();
      if (selectedId === deletedId) {
        selectEmployee("manager");
      }
      setStudioRefreshToken((n) => n + 1);
    } catch (err) {
      setLifecycleError(errorText(err));
    } finally {
      setLifecycleBusy(false);
    }
  }, [deleteTarget, loadManagers, selectEmployee, selectedId]);

  const commitHeaderRename = async () => {
    const trimmed = headerNameDraft.trim();
    if (!trimmed || trimmed === selectedName) {
      setHeaderRenaming(false);
      return;
    }
    try {
      await handleRenameEmployee(selectedManager, trimmed);
      setHeaderRenaming(false);
    } catch {
      // Error already shown via lifecycleError
    }
  };

  const pendingProposalsById = useMemo(
    () =>
      counts.pendingProposals !== null
        ? { [selectedId]: counts.pendingProposals }
        : undefined,
    [counts.pendingProposals, selectedId],
  );

  const handleJumpFromSoul = useCallback(
    (editTarget: string) => {
      const [tabPart, sectionPart] = editTarget.split(":");
      if (tabPart === "config") {
        setFocusSection(sectionPart || null);
        selectTab("config");
        return;
      }
      if (tabPart === "bindings") {
        setFocusSection(sectionPart || null);
        selectTab("bindings");
        return;
      }
      setFocusSection(null);
      if (sectionPart === "watches" || sectionPart === "playbooks") {
        setFocusStudioTab(sectionPart);
        setFocusStudioNonce((n) => n + 1);
      }
      selectTab("studio");
    },
    [selectTab],
  );

  const configTabs: Array<{ id: Exclude<EmployeeScopedTab, "soul">; zh: string; en: string; icon: React.ElementType }> = [
    { id: "studio", zh: "职责与自治", en: "Playbooks & Watches", icon: Sparkles },
    { id: "config", zh: "基础与模型", en: "Identity & Model", icon: Sliders },
    { id: "bindings", zh: "技能与渠道", en: "Skills & Channels", icon: Plug },
  ];

  const isGlobalOrchestration = isOrchestrationTab(activeTab);
  const isSoulPerspective = activeTab === "soul";
  const formatCount = (n: number | null) => (n === null ? "–" : String(n));
  const allTools = selectedManager.builtin || selectedManager.tools === "all";

  return (
    <div
      data-digital-employee-hub=""
      className="flex h-full min-h-0 flex-col bg-background md:flex-row"
    >
      {/* Left Master Pane: Persistent Searchable Digital Employee Roster + Roles & Orchestration */}
      <DigitalEmployeeRosterPane
        managers={managers}
        selectedId={selectedManager.id}
        activeOrchestrationTab={isGlobalOrchestration ? activeTab : null}
        pendingProposalsById={pendingProposalsById}
        creatingNew={creatingNew}
        consolidating={consolidating}
        onSelect={selectEmployee}
        onSelectOrchestration={(tab) => {
          setFocusSection(null);
          selectTab(tab);
        }}
        onToggleCreate={() => {
          setConsolidating(false);
          setCreatingNew((v) => !v);
        }}
        onToggleConsolidate={() => {
          setCreatingNew(false);
          setConsolidating((v) => !v);
        }}
        onRenameEmployee={handleRenameEmployee}
        onToggleArchiveEmployee={handleToggleArchiveEmployee}
        onRequestDeleteEmployee={(target) => {
          setLifecycleError("");
          setDeleteTarget(target);
        }}
      />

      {/* Right Center Detail Workspace */}
      <div className="flex min-h-0 min-w-0 flex-1 flex-col bg-background">
        {/* Top Header: Employee Mode vs Global Roles & Orchestration Mode */}
        <div className="shrink-0 border-b border-border/70 bg-background/95 px-4 py-2.5 sm:px-5">
          {isGlobalOrchestration && !creatingNew && !consolidating ? (
            <>
              <div className="flex flex-wrap items-center justify-between gap-2.5">
                <div className="flex min-w-0 flex-wrap items-center gap-2">
                  <Sliders className="h-4 w-4 shrink-0 text-primary" aria-hidden="true" />
                  <h1 className="truncate text-sm font-semibold tracking-tight text-foreground sm:text-base">
                    {tx("全局配置", "Global Configuration")}
                  </h1>
                </div>
                <div className="flex items-center gap-1.5">
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    disabled={summaryRefreshing}
                    aria-label={tx("刷新状态摘要", "Refresh summary")}
                    title={tx("刷新状态摘要", "Refresh summary")}
                    onClick={() => void refreshAll()}
                    className="h-7 w-7 p-0"
                  >
                    <RefreshCw className={cn("h-3.5 w-3.5", summaryRefreshing && "animate-spin")} aria-hidden="true" />
                  </Button>
                </div>
              </div>
              <div
                role="tablist"
                aria-label={tx("全局配置分区", "Global Configuration sections")}
                className="mt-2.5 flex min-w-0 items-center gap-1 overflow-x-auto overscroll-x-contain whitespace-nowrap pt-0.5"
              >
                {ORCHESTRATION_ITEMS.map(({ id: tabId, zh, en, icon: Icon }) => {
                  const active = activeTab === tabId;
                  return (
                    <button
                      key={tabId}
                      type="button"
                      role="tab"
                      data-hub-tab={tabId}
                      aria-selected={active}
                      onClick={() => selectTab(tabId)}
                      className={cn(
                        "inline-flex h-7 shrink-0 whitespace-nowrap items-center gap-1.5 rounded-lg px-2.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11",
                        active
                          ? "bg-muted/85 text-foreground shadow-sm"
                          : "text-muted-foreground hover:bg-accent/60 hover:text-foreground",
                      )}
                    >
                      <Icon className="h-3.5 w-3.5 shrink-0 opacity-80" aria-hidden="true" />
                      <span>{tx(zh, en)}</span>
                    </button>
                  );
                })}
              </div>
            </>
          ) : (
            <>
              <div className="flex flex-wrap items-center justify-between gap-2.5">
                <div className="flex min-w-0 flex-wrap items-center gap-2">
                  <Sparkles className="h-4 w-4 shrink-0 text-primary" aria-hidden="true" />
                  {headerRenaming ? (
                    <div className="flex items-center gap-1">
                      <Input
                        ref={headerRenameInputRef}
                        data-employee-header-rename-input=""
                        value={headerNameDraft}
                        maxLength={60}
                        disabled={lifecycleBusy}
                        onChange={(e) => setHeaderNameDraft(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === "Enter") {
                            e.preventDefault();
                            void commitHeaderRename();
                          } else if (e.key === "Escape") {
                            e.preventDefault();
                            setHeaderRenaming(false);
                          }
                        }}
                        aria-label={tx("修改 Bot 名称", "Edit Bot name")}
                        className="h-7 w-44 text-sm font-semibold"
                      />
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        disabled={lifecycleBusy || !headerNameDraft.trim()}
                        aria-label={tx("保存名称", "Save name")}
                        onClick={() => void commitHeaderRename()}
                        className="h-7 w-7 p-0 text-primary"
                      >
                        <Check className="h-3.5 w-3.5" aria-hidden="true" />
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        disabled={lifecycleBusy}
                        aria-label={tx("取消改名", "Cancel rename")}
                        onClick={() => setHeaderRenaming(false)}
                        className="h-7 w-7 p-0 text-muted-foreground"
                      >
                        <X className="h-3.5 w-3.5" aria-hidden="true" />
                      </Button>
                    </div>
                  ) : (
                    <>
                      <h1 className="truncate text-sm font-semibold tracking-tight text-foreground sm:text-base">
                        {selectedName}
                      </h1>
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        data-employee-header-rename=""
                        aria-label={tx("修改 Bot 名称", "Rename Bot")}
                        title={tx("改名", "Rename")}
                        onClick={() => {
                          setHeaderNameDraft(selectedName);
                          setHeaderRenaming(true);
                        }}
                        className="h-6 w-6 p-0 text-muted-foreground hover:text-foreground"
                      >
                        <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
                      </Button>
                    </>
                  )}
                  <Badge variant="outline" className="font-mono text-[10px]">
                    {selectedManager.id}
                  </Badge>
                  <Badge
                    variant={
                      selectedManager.archived
                        ? "outline"
                        : selectedManager.enabled
                          ? "success"
                          : "outline"
                    }
                    className="text-[10px]"
                  >
                    {selectedManager.archived
                      ? tx("已归档", "Archived")
                      : selectedManager.enabled
                        ? tx("已启用", "Enabled")
                        : tx("已停用", "Disabled")}
                  </Badge>
                  {selectedManager.profile_name && (
                    <Badge variant="outline" className="hidden text-[10px] sm:inline-flex">
                      {selectedManager.profile_name}
                    </Badge>
                  )}
                </div>

                <div className="flex flex-wrap items-center gap-1.5">
                  {!selectedManager.builtin && !selectedManager.enabled && (
                    <>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        data-employee-header-archive=""
                        disabled={lifecycleBusy}
                        onClick={() =>
                          void handleToggleArchiveEmployee(selectedManager, !selectedManager.archived)
                        }
                        className="h-7 gap-1 text-xs"
                      >
                        {selectedManager.archived ? (
                          <>
                            <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                            <span>{tx("恢复", "Restore")}</span>
                          </>
                        ) : (
                          <>
                            <Archive className="h-3.5 w-3.5" aria-hidden="true" />
                            <span>{tx("归档", "Archive")}</span>
                          </>
                        )}
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        data-employee-header-delete=""
                        disabled={lifecycleBusy}
                        onClick={() => {
                          setLifecycleError("");
                          setDeleteTarget(selectedManager);
                        }}
                        className="h-7 gap-1 text-xs text-destructive hover:bg-destructive/10 hover:text-destructive"
                      >
                        <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                        <span>{tx("删除", "Delete")}</span>
                      </Button>
                    </>
                  )}
                  {/* Dual Perspective Switcher: Configuration Center vs Prompt Assembly (SOUL.md) */}
                  <div
                    role="tablist"
                    aria-label={tx("Bot 展示视角", "Bot view perspective")}
                    className="inline-flex rounded-lg border border-border bg-muted/40 p-0.5"
                  >
                    <button
                      type="button"
                      role="tab"
                      data-hub-perspective="config"
                      aria-selected={!isSoulPerspective && !creatingNew && !consolidating}
                      onClick={() => selectTab(lastConfigTab)}
                      className={cn(
                        "inline-flex h-7 items-center gap-1.5 rounded-md px-2.5 text-xs font-medium transition-colors",
                        !isSoulPerspective && !creatingNew && !consolidating
                          ? "bg-background text-foreground shadow-sm"
                          : "text-muted-foreground hover:text-foreground",
                      )}
                    >
                      <Sliders className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>{tx("配置中心", "Configuration")}</span>
                    </button>
                    <button
                      type="button"
                      role="tab"
                      data-hub-perspective="soul"
                      data-hub-tab="soul"
                      aria-selected={isSoulPerspective && !creatingNew && !consolidating}
                      onClick={() => selectTab("soul")}
                      className={cn(
                        "inline-flex h-7 items-center gap-1.5 rounded-md px-2.5 text-xs font-medium transition-colors",
                        isSoulPerspective && !creatingNew && !consolidating
                          ? "bg-background text-foreground shadow-sm"
                          : "text-muted-foreground hover:text-foreground",
                      )}
                    >
                      <FileCode2 className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>{tx("Prompt 组装 (SOUL.md)", "Prompt Assembly (SOUL.md)")}</span>
                    </button>
                  </div>

                  <a
                    href={selectedManager.id === "manager" ? "#work" : `#work/manager/${encodeURIComponent(selectedManager.id)}`}
                    className="inline-flex h-7 shrink-0 items-center gap-1 rounded-md border border-border px-2 text-xs text-muted-foreground transition-colors hover:bg-muted/60 hover:text-foreground"
                  >
                    <span>{tx("去对话", "Chat")}</span>
                    <ExternalLink className="h-3 w-3" aria-hidden="true" />
                  </a>

                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    disabled={summaryRefreshing}
                    aria-label={tx("刷新状态摘要", "Refresh summary")}
                    title={tx("刷新状态摘要", "Refresh summary")}
                    onClick={() => void refreshAll()}
                    className="h-7 w-7 p-0"
                  >
                    <RefreshCw className={cn("h-3.5 w-3.5", summaryRefreshing && "animate-spin")} aria-hidden="true" />
                  </Button>
                </div>
              </div>

              {/* L2 Configuration Tabs (shown when in Configuration Perspective) */}
              {!isSoulPerspective && !creatingNew && !consolidating && (
                <div
                  role="tablist"
                  aria-label={tx("Bot 中心分区", "Bot Hub sections")}
                  className="mt-2.5 flex min-w-0 items-center gap-1 overflow-x-auto overscroll-x-contain whitespace-nowrap pt-0.5"
                >
                  {configTabs.map(({ id: tabId, zh, en, icon: Icon }) => {
                    const active = activeTab === tabId;
                    return (
                      <button
                        key={tabId}
                        type="button"
                        role="tab"
                        data-hub-tab={tabId}
                        aria-selected={active}
                        onClick={() => {
                          setFocusSection(null);
                          selectTab(tabId);
                        }}
                        className={cn(
                          "relative inline-flex h-7 shrink-0 whitespace-nowrap items-center gap-1.5 rounded-lg px-2.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11",
                          active
                            ? "bg-muted/85 text-foreground shadow-sm"
                            : "text-muted-foreground hover:bg-accent/60 hover:text-foreground",
                        )}
                      >
                        <Icon className="h-3.5 w-3.5 shrink-0 opacity-80" aria-hidden="true" />
                        <span>{tx(zh, en)}</span>
                        {tabId === "studio" && counts.pendingProposals !== null && counts.pendingProposals > 0 && (
                          <Badge
                            variant="warning"
                            aria-label={tx(
                              `${counts.pendingProposals} 项待审学习提案`,
                              `${counts.pendingProposals} pending proposals`,
                            )}
                            className="h-4 min-w-4 justify-center px-1 py-0 text-[10px] leading-none tabular-nums"
                          >
                            {counts.pendingProposals > 99 ? "99+" : counts.pendingProposals}
                          </Badge>
                        )}
                      </button>
                    );
                  })}
                </div>
              )}
            </>
          )}
        </div>

            {/* Main Scrollable Detail Body */}
        <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
          <div className="mx-auto flex max-w-5xl flex-col gap-4 p-4 sm:p-5">
            {lifecycleError && !deleteTarget && (
              <div
                role="alert"
                className="flex items-start justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
              >
                <span className="min-w-0 break-words">{lifecycleError}</span>
                <button
                  type="button"
                  aria-label={tx("关闭错误提示", "Dismiss error")}
                  onClick={() => setLifecycleError("")}
                  className="shrink-0 rounded p-0.5 hover:bg-destructive/15"
                >
                  <X className="h-3.5 w-3.5" aria-hidden="true" />
                </button>
              </div>
            )}
            {/* Inline Create New Digital Employee Panel */}
            {creatingNew && chatOnboardingEnabled && !useAdvancedCreateForm && (
              <BotQuickOnboardingModal
                onCreated={(newId, workHash) => {
                  setCreatingNew(false);
                  setUseAdvancedCreateForm(false);
                  void loadManagers().then(() => {
                    selectEmployee(newId);
                    if (typeof window !== "undefined" && workHash) {
                      window.location.hash = workHash;
                    }
                  });
                }}
                onSwitchToAdvanced={() => setUseAdvancedCreateForm(true)}
                onClose={() => {
                  setCreatingNew(false);
                  setUseAdvancedCreateForm(false);
                }}
              />
            )}
            {creatingNew && (!chatOnboardingEnabled || useAdvancedCreateForm) && (
              <Card data-employee-create-panel="" className="space-y-4 border-primary/30 p-4 sm:p-5">
                <div className="flex items-center justify-between gap-2">
                  <div>
                    <h2 className="text-sm font-semibold text-foreground">
                      {tx("新建 Bot", "Create Bot")}
                    </h2>
                    <p className="text-xs text-muted-foreground">
                      {tx(
                        "创建独立职责提示词、模型 Profile、工具权限与路由别名的 Bot（协调者）。",
                        "Create a dedicated Bot (Coordinator) with its own SOUL prompt, Agent Profile, tools, and routing aliases.",
                      )}
                    </p>
                  </div>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    aria-label={tx("关闭新建面板", "Close create panel")}
                    onClick={() => setCreatingNew(false)}
                    className="h-7 w-7 p-0"
                  >
                    <X className="h-4 w-4" aria-hidden="true" />
                  </Button>
                </div>

                <ManagerForm
                  manager={null}
                  reload={async () => {
                    await loadManagers();
                  }}
                  onCreated={(newId) => {
                    setCreatingNew(false);
                    selectEmployee(newId);
                  }}
                  onDone={() => setCreatingNew(false)}
                />

                <div className="border-t border-border/60 pt-3">
                  <ExampleManager
                    key={`hub-example-${exampleKey}`}
                    reload={async () => {
                      await loadManagers();
                    }}
                    onDone={() => {
                      setExampleKey((n) => n + 1);
                      setCreatingNew(false);
                    }}
                  />
                </div>
              </Card>
            )}

            {/* Inline Scenario Employee Consolidation Panel */}
            {consolidating && (
              <div data-employee-consolidate-panel="" className="space-y-2">
                <div className="flex items-center justify-between">
                  <h2 className="text-sm font-semibold text-foreground">
                    {tx("归并停用 Bot 配置", "Consolidate Bots")}
                  </h2>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    onClick={() => setConsolidating(false)}
                    className="h-7 gap-1 text-xs"
                  >
                    <X className="h-3.5 w-3.5" aria-hidden="true" />
                    {tx("返回", "Back")}
                  </Button>
                </div>
                <ManagerConsolidationPanel
                  reload={async () => {
                    await loadManagers();
                    setStudioRefreshToken((n) => n + 1);
                  }}
                />
              </div>
            )}

            {/* Selected Employee Overview & Live Status Summary Strip */}
            {!creatingNew && !consolidating && (
              <>
                {!isGlobalOrchestration && (
                  <Card className="min-w-0 space-y-3 p-4">
                    <div className="flex flex-wrap items-start justify-between gap-3">
                      <div className="min-w-0 space-y-1">
                        <p className="text-xs text-muted-foreground">
                          {selectedManager.description ||
                            tx(
                              "统一查看并编辑该 Bot 的基座模型、核心提示词、人设、技能与连接器、职责手册、实体盯防与 SOUL.md 启始组装状态。",
                              "Inspect and configure this Bot's model profile, SOUL prompt, persona, skills/connectors, playbooks, watches, and SOUL.md startup assembly.",
                            )}
                        </p>
                        <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-muted-foreground">
                          <Badge variant="outline" className="h-5 px-1.5 text-[10px]">
                            {allTools ? tx("全工具权限", "All tools") : tx("仅任务工具", "Tasks only")}
                          </Badge>
                          <Badge variant="outline" className="h-5 px-1.5 text-[10px]">
                            {selectedManager.task_scope === "projects"
                              ? tx(
                                  `指定项目 (${selectedManager.scope_project_ids.length})`,
                                  `Scoped projects (${selectedManager.scope_project_ids.length})`,
                                )
                              : selectedManager.builtin || selectedManager.task_scope === "all"
                                ? tx("全部任务可见", "Every task")
                                : tx("仅自身任务", "Own tasks")}
                          </Badge>
                          <Badge variant="outline" className="h-5 px-1.5 text-[10px]">
                            {selectedManager.routing_mode === "global"
                              ? tx("全局自动路由", "Global routing")
                              : selectedManager.routing_mode === "off"
                                ? tx("路由关闭", "Routing off")
                                : tx("显式 #别名路由", "Explicit routing")}
                          </Badge>
                          {(selectedManager.routing_aliases ?? []).map((alias) => (
                            <Badge key={alias} variant="default" className="h-5 px-1.5 font-mono text-[10px]">
                              #{alias}
                            </Badge>
                          ))}
                        </div>
                      </div>

                      {!isSoulPerspective && (
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          onClick={() => selectTab("soul")}
                          className="h-7 shrink-0 gap-1.5 text-xs"
                        >
                          <Layers className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
                          {tx("查看启始状态 (SOUL.md)", "Inspect SOUL.md")}
                        </Button>
                      )}
                    </div>

                    <div
                      aria-label={tx("Bot 状态总览", "Bot status summary")}
                      className="flex flex-wrap items-center gap-2 border-t border-border/70 pt-3"
                    >
                      <div
                        data-hub-stat="playbooks"
                        className="inline-flex items-center gap-1.5 rounded-md border border-border bg-muted/30 px-2.5 py-1 text-xs"
                      >
                        <BookMarked className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
                        <span className="text-muted-foreground">{tx("活跃职责手册", "Active Playbooks")}</span>
                        <Badge variant="outline" className="h-5 px-1.5 font-mono text-[11px]">
                          {formatCount(counts.activePlaybooks)}
                        </Badge>
                      </div>

                      <div
                        data-hub-stat="watches"
                        className="inline-flex items-center gap-1.5 rounded-md border border-border bg-muted/30 px-2.5 py-1 text-xs"
                      >
                        <Eye className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
                        <span className="text-muted-foreground">{tx("活跃盯防", "Active Watches")}</span>
                        <Badge variant="outline" className="h-5 px-1.5 font-mono text-[11px]">
                          {formatCount(counts.activeWatches)}
                        </Badge>
                      </div>

                      <div
                        data-hub-stat="proposals"
                        className="inline-flex items-center gap-1.5 rounded-md border border-border bg-muted/30 px-2.5 py-1 text-xs"
                      >
                        <Lightbulb className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
                        <span className="text-muted-foreground">{tx("待审学习提案", "Pending Proposals")}</span>
                        <Badge
                          variant={counts.pendingProposals && counts.pendingProposals > 0 ? "warning" : "outline"}
                          className="h-5 px-1.5 font-mono text-[11px]"
                        >
                          {formatCount(counts.pendingProposals)}
                        </Badge>
                      </div>
                    </div>
                  </Card>
                )}

                {/* Active Perspective / Tab Body */}
                <div role="tabpanel" className="min-w-0 space-y-4">
                  {activeTab === "soul" && (
                    <DigitalEmployeeSoulView
                      key={`soul:${selectedManager.id}`}
                      managerId={selectedManager.id}
                      refreshToken={studioRefreshToken}
                      onJumpToConfig={handleJumpFromSoul}
                      onOpenPromptDiet={() => {
                        setShowDietPanel(true);
                        selectTab("studio");
                      }}
                    />
                  )}

                  {activeTab === "config" && (
                    <DigitalEmployeeConfigPanel
                      key={`config:${selectedManager.id}`}
                      manager={selectedManager}
                      focusSection={focusSection}
                      reloadManagers={() => loadManagers()}
                      onConfigSaved={() => setStudioRefreshToken((n) => n + 1)}
                      onDeleted={() => selectEmployee("manager")}
                    />
                  )}

                  {activeTab === "bindings" && (
                    <DigitalEmployeeBindingsPanel
                      key={`bindings:${selectedManager.id}`}
                      manager={selectedManager}
                      managers={managers}
                      focusSection={focusSection}
                      reloadManagers={() => loadManagers()}
                      onConfigSaved={() => setStudioRefreshToken((n) => n + 1)}
                    />
                  )}

                  {activeTab === "studio" && (
                    <>
                      <PendingLearningProposalsBanner
                        key={`learning-banner:${selectedManager.id}`}
                        proposals={pendingProposalsList}
                        onDecided={async () => {
                          await loadEmployeeCounts(selectedManager.id);
                          setStudioRefreshToken((n) => n + 1);
                        }}
                      />
                      {showDietPanel && !selectedManager.builtin && (
                        <div className="space-y-2">
                          <div className="flex items-center justify-end">
                            <Button
                              type="button"
                              size="sm"
                              variant="ghost"
                              onClick={() => setShowDietPanel(false)}
                              className="h-7 gap-1 text-xs text-muted-foreground"
                            >
                              <X className="h-3.5 w-3.5" aria-hidden="true" />
                              {tx("收起瘦身向导", "Hide Prompt Diet")}
                            </Button>
                          </div>
                          <PromptDietWizard
                            key={`diet:${selectedManager.id}`}
                            managerId={selectedManager.id}
                            managerName={selectedName}
                            systemPrompt={selectedManager.system_prompt}
                            onApplied={async () => {
                              await loadManagers();
                              await loadEmployeeCounts(selectedManager.id);
                              setStudioRefreshToken((n) => n + 1);
                            }}
                          />
                        </div>
                      )}
                      <DigitalEmployeeStudio
                        key={`studio:${selectedManager.id}`}
                        managerId={selectedManager.id}
                        managerName={selectedName}
                        defaultOpen
                        collapsible={false}
                        refreshToken={studioRefreshToken}
                        focusTab={focusStudioTab}
                        focusNonce={focusStudioNonce}
                        onDataMutated={() => void loadEmployeeCounts(selectedManager.id)}
                      />
                    </>
                  )}

                  {activeTab === "roles" && (
                    <div data-employee-roles-section="">
                      <RolesSection sub={innerSub} />
                    </div>
                  )}

                  {activeTab === "workflows" && (
                    <div data-employee-workflows-section="">
                      <WorkflowsSection />
                    </div>
                  )}

                  {activeTab === "catalog" && (
                    <div data-employee-catalog-section="">
                      <CatalogCard />
                    </div>
                  )}

                  {activeTab === "governance" && (
                    <div className="space-y-5">
                      <Card className="min-w-0 p-3.5">
                        <div
                          aria-label={tx("全局治理状态总览", "Global governance status summary")}
                          className="flex flex-wrap items-center gap-2"
                        >
                          <div
                            data-hub-stat="dnd"
                            className="inline-flex items-center gap-1.5 rounded-md border border-border bg-muted/30 px-2.5 py-1 text-xs"
                          >
                            <BellOff className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
                            <span className="text-muted-foreground">{tx("主动投递降噪", "Proactive DND")}</span>
                            <Badge variant={delivery?.enabled ? "success" : "outline"} className="h-5 px-1.5 text-[11px]">
                              {delivery === null
                                ? "–"
                                : delivery.enabled
                                  ? tx("已开启", "On")
                                  : tx("未开启", "Off")}
                            </Badge>
                          </div>

                          <div
                            data-hub-stat="triage"
                            className="inline-flex items-center gap-1.5 rounded-md border border-border bg-muted/30 px-2.5 py-1 text-xs"
                          >
                            <Filter className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
                            <span className="text-muted-foreground">{tx("事件分诊", "Event Triage")}</span>
                            <Badge variant={triage?.enabled ? "success" : "outline"} className="h-5 px-1.5 text-[11px]">
                              {triage === null
                                ? "–"
                                : triage.enabled
                                  ? tx(`已开启 · ${triage.max_turns_per_day}/天`, `On · ${triage.max_turns_per_day}/day`)
                                  : tx("已关闭", "Off")}
                            </Badge>
                          </div>
                        </div>
                      </Card>
                      <ProactiveGovernanceCard onApplied={() => void loadGovernanceStatus()} />
                      <EventTriageCard
                        settings={triage}
                        loading={triageLoading}
                        loadError={triageLoadError}
                        onUpdated={(next) => setTriage(next)}
                      />
                    </div>
                  )}

                  {activeTab === "intents" && <IntentRulesSettings />}
                </div>
              </>
            )}
          </div>
        </div>
      </div>
      {deleteTarget && (
        <ConfirmDialog
          title={tx(
            `确认删除 Bot「${formatEmployeeDisplayName(deleteTarget, locale)}」`,
            `Delete Bot "${formatEmployeeDisplayName(deleteTarget, locale)}"`,
          )}
          onClose={() => {
            if (!lifecycleBusy) {
              setDeleteTarget(null);
              setLifecycleError("");
            }
          }}
        >
          <div className="space-y-3 text-xs">
            <p className="text-muted-foreground">
              {deleteTarget.enabled
                ? tx(
                    "删除后该 Bot 不再出现在 Bots 列表中，历史会话会保留且其 Key 不可复用。",
                    "Its conversations remain stored, it will no longer appear in the Bots roster, and its key cannot be reused.",
                  )
                : tx(
                    "该停用 Bot 的历史任务与定时计划（置为停用）将安全转挂至默认秘书名下保存，残留群聊绑定会被清理，其 Key 不可复用。",
                    "Historical tasks and disabled schedules will be safely reassigned to the default Secretary to preserve history, leftover chat bindings will be cleared, and its key cannot be reused.",
                  )}
            </p>
            {lifecycleError && (
              <p role="alert" className="text-destructive">
                {lifecycleError}
              </p>
            )}
            <div className="flex gap-2">
              <Button
                type="button"
                size="sm"
                variant="destructive"
                data-confirm-delete-employee=""
                disabled={lifecycleBusy}
                onClick={() => void handleConfirmDeleteEmployee()}
              >
                {lifecycleBusy && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                {tx("确认删除", "Confirm Delete")}
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={lifecycleBusy}
                onClick={() => {
                  setDeleteTarget(null);
                  setLifecycleError("");
                }}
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
