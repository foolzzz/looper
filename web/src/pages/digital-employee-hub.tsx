import { useCallback, useEffect, useId, useState } from "react";
import {
  BellOff,
  BookMarked,
  Check,
  ChevronDown,
  ChevronRight,
  Eye,
  Filter,
  GitBranch,
  Lightbulb,
  Loader2,
  RefreshCw,
  ShieldCheck,
  Sliders,
  Sparkles,
  X,
} from "lucide-react";
import { ConfirmDialog } from "@/components/confirm-dialog";
import { DigitalEmployeeStudio } from "@/components/digital-employee-studio";
import { IntentRulesSettings } from "@/components/intent-rules-settings";
import { ProactiveGovernanceCard } from "@/components/proactive-governance-card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import {
  DEFAULT_DIGITAL_EMPLOYEE_NAME,
  digitalEmployeeDisplayName,
  fetchManagerRoster,
  type ManagerRosterItem,
} from "@/components/work-agent-sessions";
import {
  decideLearningProposal,
  listEntityWatches,
  listLearningProposals,
  listPlaybooks,
  type LearningProposalRecord,
  type LearningTargetKind,
} from "@/lib/api-digital-employees";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";
import { callV1, confirmV1, type V1PendingConfirmation } from "@/lib/v1";

type HubTab = "studio" | "governance" | "intents";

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

const SELECT_CLS =
  "rounded-md border border-input bg-background px-2.5 py-1.5 text-sm text-foreground " +
  "pointer-coarse:h-11 pointer-coarse:text-base focus:outline-none focus:ring-2 focus:ring-primary/50";

function formatEmployeeLabel(item: ManagerRosterItem, locale: "zh" | "en"): string {
  const normalized = item.id === "manager" ? digitalEmployeeDisplayName(item.name) : (item.name.trim() || item.id);
  if (locale === "en" && normalized === DEFAULT_DIGITAL_EMPLOYEE_NAME) {
    return "Digital Employee";
  }
  return normalized;
}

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
              "控制已确认的事件分诊订阅是否运行并唤醒数字员工处理重要事件；超出每日轮次上限的事件自动沉淀至晨报汇总。",
              "Controls whether confirmed triage subscriptions run and wake the Digital Employee on important events; events beyond the daily turn cap fold into the morning brief.",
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
                ? tx("重要订阅事件将实时进入数字员工分诊流程。", "Important subscription events are routed to live triage.")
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
  return "studio";
}

function managerFromQuery(sub?: string, query?: string): string | null {
  const rawQuery = query || (sub && sub.includes("?") ? sub.slice(sub.indexOf("?") + 1) : "");
  if (!rawQuery) return null;
  const val = new URLSearchParams(rawQuery).get("manager")?.trim();
  return val || null;
}

/** Top-level Digital Employee Command Center rendered at #employee[/governance|/intents]. */
export function DigitalEmployeeHubPage({
  sub = "",
  query = "",
  onNavigate,
}: {
  sub?: string;
  query?: string;
  onNavigate?: (sub: string, query?: string, replace?: boolean) => void;
} = {}) {
  const id = useId();
  const { locale, tx } = useWorkLocale();
  const [roster, setRoster] = useState<ManagerRosterItem[]>([
    { id: "manager", name: DEFAULT_DIGITAL_EMPLOYEE_NAME, enabled: true },
  ]);
  const [localSelectedId, setLocalSelectedId] = useState(() => managerFromQuery(sub, query) ?? "manager");
  const [localTab, setLocalTab] = useState<HubTab>(() => hubTabFromSub(sub));

  const activeTab: HubTab = onNavigate ? hubTabFromSub(sub) : localTab;
  const selectedId = onNavigate ? (managerFromQuery(sub, query) ?? localSelectedId) : localSelectedId;

  useEffect(() => {
    const qMgr = managerFromQuery(sub, query);
    if (qMgr) setLocalSelectedId(qMgr);
  }, [sub, query]);

  const selectTab = useCallback(
    (nextTab: HubTab) => {
      setLocalTab(nextTab);
      if (onNavigate) {
        const nextSub = nextTab === "studio" ? "" : nextTab;
        const nextQuery = selectedId !== "manager" ? `manager=${encodeURIComponent(selectedId)}` : "";
        onNavigate(nextSub, nextQuery);
      }
    },
    [onNavigate, selectedId],
  );

  const selectEmployee = useCallback(
    (nextId: string) => {
      setLocalSelectedId(nextId);
      if (onNavigate) {
        const nextSub = activeTab === "studio" ? "" : activeTab;
        const nextQuery = nextId !== "manager" ? `manager=${encodeURIComponent(nextId)}` : "";
        onNavigate(nextSub, nextQuery, true);
      }
    },
    [onNavigate, activeTab],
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

  // Load Digital Employee roster
  useEffect(() => {
    const controller = new AbortController();
    fetchManagerRoster(controller.signal)
      .then((items) => {
        if (controller.signal.aborted || items.length === 0) return;
        setRoster(items);
        setLocalSelectedId((prev) => (items.some((item) => item.id === prev) ? prev : items[0].id));
      })
      .catch(() => {
        // Fallback default manager item stays selectable.
      });
    return () => controller.abort();
  }, []);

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
    const pendingList = propsRes.status === "fulfilled"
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
    const controller = new AbortController();
    void loadGovernanceStatus(controller.signal);
    return () => controller.abort();
  }, [loadGovernanceStatus]);

  useEffect(() => {
    const controller = new AbortController();
    void loadEmployeeCounts(selectedId, controller.signal);
    return () => controller.abort();
  }, [selectedId, loadEmployeeCounts]);

  const refreshAll = useCallback(async () => {
    setSummaryRefreshing(true);
    try {
      await Promise.all([loadEmployeeCounts(selectedId), loadGovernanceStatus()]);
    } finally {
      setSummaryRefreshing(false);
    }
  }, [loadEmployeeCounts, loadGovernanceStatus, selectedId]);

  const selectedItem = roster.find((item) => item.id === selectedId) ?? roster[0];
  const selectedName = selectedItem
    ? formatEmployeeLabel(selectedItem, locale)
    : locale === "en"
      ? "Digital Employee"
      : DEFAULT_DIGITAL_EMPLOYEE_NAME;

  const hubTabs: Array<{ id: HubTab; zh: string; en: string; icon: React.ElementType }> = [
    { id: "studio", zh: "职责与盯防", en: "Playbooks & Watches", icon: Sparkles },
    { id: "governance", zh: "主动治理与降噪", en: "Governance & Noise", icon: ShieldCheck },
    { id: "intents", zh: "意图规则", en: "Intent Rules", icon: GitBranch },
  ];

  const formatCount = (n: number | null) => (n === null ? "–" : String(n));

  return (
    <div data-digital-employee-hub="" className="flex h-full min-h-0 flex-col bg-background">
      {/* Level-2 Top Tab Bar — visually aligned with WorkTopTabs */}
      <div className="flex h-10 min-w-0 max-w-full shrink-0 items-center justify-between gap-2 overflow-x-auto overscroll-x-contain whitespace-nowrap border-b border-border/70 bg-background/90 px-3">
        <div
          role="tablist"
          aria-label={tx("数字员工中心分区", "Digital Employee Hub sections")}
          className="flex shrink-0 items-center gap-1"
        >
          {hubTabs.map(({ id: tabId, zh, en, icon: Icon }) => {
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
                  "relative inline-flex h-7 shrink-0 whitespace-nowrap items-center gap-1.5 rounded-lg px-2.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:h-9",
                  active
                    ? "bg-muted/85 text-foreground shadow-[0_1px_2px_rgba(0,0,0,0.04)]"
                    : "text-muted-foreground hover:bg-accent/60 hover:text-foreground",
                )}
              >
                <Icon className="h-3.5 w-3.5 shrink-0 opacity-80" aria-hidden="true" />
                <span>{tx(zh, en)}</span>
                {tabId === "studio" && counts.pendingProposals !== null && counts.pendingProposals > 0 && (
                  <Badge
                    variant="warning"
                    aria-label={tx(`${counts.pendingProposals} 项待审学习提案`, `${counts.pendingProposals} pending proposals`)}
                    className="h-4 min-w-4 justify-center px-1 py-0 text-[10px] leading-none tabular-nums"
                  >
                    {counts.pendingProposals > 99 ? "99+" : counts.pendingProposals}
                  </Badge>
                )}
              </button>
            );
          })}
        </div>

        <div className="flex shrink-0 items-center gap-1.5">
          <label htmlFor={`${id}-employee-select`} className="sr-only">
            {tx("当前数字员工", "Digital Employee")}
          </label>
          <select
            id={`${id}-employee-select`}
            aria-label={tx("选择数字员工", "Select Digital Employee")}
            value={selectedId}
            onChange={(event) => selectEmployee(event.target.value)}
            className={cn(SELECT_CLS, "h-7 py-0 text-xs")}
          >
            {roster.map((item) => (
              <option key={item.id} value={item.id}>
                {formatEmployeeLabel(item, locale)} ({item.id})
              </option>
            ))}
          </select>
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
          <a
            href="#settings/managers"
            className="inline-flex h-7 shrink-0 items-center gap-1 rounded-md px-2 text-xs text-muted-foreground transition-colors hover:bg-accent/60 hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <Sliders className="h-3 w-3 shrink-0" aria-hidden="true" />
            <span>{tx("实例设置", "Managers")}</span>
          </a>
        </div>
      </div>

      {/* Main Scrollable Content */}
      <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
        <div className="mx-auto flex max-w-6xl flex-col gap-5 p-4 sm:p-6">
          {/* Compact Overview & Live Status Summary Strip */}
          <Card className="min-w-0 space-y-3 p-4 sm:p-5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="min-w-0 space-y-0.5">
                <div className="flex flex-wrap items-center gap-2">
                  <Sparkles className="h-4 w-4 text-primary" aria-hidden="true" />
                  <h1 className="text-base font-semibold tracking-tight text-foreground">
                    {tx("数字员工中心", "Digital Employee Hub")}
                  </h1>
                  <Badge variant="outline" className="font-mono text-[11px]">
                    {selectedId}
                  </Badge>
                </div>
                <p className="text-xs text-muted-foreground">
                  {tx(
                    "统筹管理数字员工的职责手册、实体盯防、主动投递降噪、事件分诊与意图规则。",
                    "Manage Digital Employee playbooks, entity watches, proactive delivery governance, event triage, and intent rules.",
                  )}
                </p>
              </div>
            </div>

            <div
              aria-label={tx("数字员工状态总览", "Digital Employee status summary")}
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

          {/* Active L2 Tab Content */}
          <div role="tabpanel" className="min-w-0 space-y-5">
            {activeTab === "studio" && (
              <>
                <PendingLearningProposalsBanner
                  key={`learning-banner:${selectedId}`}
                  proposals={pendingProposalsList}
                  onDecided={async () => {
                    await loadEmployeeCounts(selectedId);
                    setStudioRefreshToken((n) => n + 1);
                  }}
                />
                <DigitalEmployeeStudio
                  key={`studio:${selectedId}`}
                  managerId={selectedId}
                  managerName={selectedName}
                  defaultOpen
                  collapsible={false}
                  refreshToken={studioRefreshToken}
                  onDataMutated={() => void loadEmployeeCounts(selectedId)}
                />
              </>
            )}

            {activeTab === "governance" && (
              <div className="space-y-5">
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
        </div>
      </div>
    </div>
  );
}
