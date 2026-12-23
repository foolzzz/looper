import { useCallback, useEffect, useId, useRef, useState } from "react";
import {
  Activity,
  Check,
  ChevronDown,
  ChevronRight,
  KeyRound,
  Pause,
  Play,
  RefreshCw,
  RotateCcw,
  Shield,
  ShieldCheck,
  Sparkles,
  Trash2,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { LABEL, SELECT } from "@/components/registry-ui";
import {
  applyRoleTemplate,
  authorizeConnectorCredential,
  bindOwnedTrigger,
  createLearningProposal,
  decideLearningProposal,
  deleteConnectorCredential,
  deletePlaybook,
  detectRuleOfThree,
  listCollabRequests,
  listConnectorCredentials,
  listEntityWatches,
  listInboundEvents,
  listLearningProposals,
  listLedgerHeartbeatHistory,
  listOwnedTriggers,
  listPlaybooks,
  listRoleTemplates,
  listTrustPolicies,
  matchPlaybooks,
  pollEntityWatchesNow,
  recordTrustOutcome,
  respondCollabRequest,
  runLedgerHeartbeat,
  runScratchpadTidy,
  sendCollabRequest,
  setTrustPolicy,
  transitionEntityWatch,
  unbindOwnedTrigger,
  undoScratchpadTidy,
  upsertConnectorCredential,
  upsertEntityWatch,
  upsertPlaybook,
  verifyEntityWatchFingerprint,
  type ActionPolicy,
  type AutonomyLevel,
  type CallerTier,
  type CollabKind,
  type CollabState,
  type ConnectorAuthorizeResult,
  type DigitalEmployeePlaybook,
  type EmployeeCollabRequestRecord,
  type EntityWatchRecord,
  type HeartbeatOutcome,
  type HostConnectorCredentialRecord,
  type InboundEventDecision,
  type InboundEventLogRecord,
  type LearningProposalRecord,
  type LearningProposalStatus,
  type LearningTargetKind,
  type LedgerHeartbeatRunRecord,
  type LedgerHeartbeatRunResult,
  type MatchedPlaybook,
  type OwnedTriggerBinding,
  type RoleTemplateRecord,
  type RuleOfThreeResult,
  type ScratchpadTidyResult,
  type StakesLevel,
  type TriggerKind,
  type TrustPolicyRecord,
  type WatchState,
} from "@/lib/api-digital-employees";
import {
  MeetingBriefPanel,
  OncallWarRoomPanel,
  PortableBlueprintPanel,
  StudioBanner,
} from "@/components/digital-employee-copilot-panels";
import { BotMemoryPanel } from "@/components/bot-memory-panel";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { V1Error } from "@/lib/v1";

type StudioTab =
  | "playbooks"
  | "memory"
  | "triggers"
  | "watches"
  | "trust"
  | "templates"
  | "scratchpad"
  | "events"
  | "learning"
  | "collab"
  | "vault"
  | "warroom"
  | "brief"
  | "blueprint";

const AUTONOMY_LEVELS: AutonomyLevel[] = ["L0_suggest", "L1_confirm", "L2_act_notify", "L3_silent"];
const STAKES_LEVELS: StakesLevel[] = ["low", "medium", "high", "critical"];

function watchStateVariant(state: WatchState): "outline" | "warning" | "destructive" | "success" {
  if (state === "circuit_broken") return "destructive";
  if (state === "human_takeover_paused" || state === "waiting_gate") return "warning";
  if (state === "resolved") return "success";
  return "outline";
}

function stakesVariant(stakes: StakesLevel): "outline" | "warning" | "destructive" {
  if (stakes === "critical") return "destructive";
  if (stakes === "high") return "warning";
  return "outline";
}

function decisionVariant(decision: InboundEventDecision): "outline" | "warning" | "destructive" | "success" {
  if (decision === "dispatched") return "success";
  if (decision === "human_takeover_paused" || decision === "bot_filtered") return "warning";
  if (decision === "self_loop_ignored") return "destructive";
  return "outline";
}

function proposalStatusVariant(status: LearningProposalStatus): "outline" | "warning" | "destructive" | "success" {
  if (status === "applied" || status === "approved") return "success";
  if (status === "rejected") return "destructive";
  return "warning";
}

function collabStateVariant(state: CollabState): "outline" | "warning" | "destructive" | "success" {
  if (state === "answered" || state === "accepted") return "success";
  if (state === "rejected") return "destructive";
  if (state === "open") return "warning";
  return "outline";
}

function heartbeatOutcomeVariant(outcome: HeartbeatOutcome): "success" | "destructive" {
  return outcome === "HEARTBEAT_OK" ? "success" : "destructive";
}

function policyVariant(policy: ActionPolicy): "success" | "warning" | "destructive" {
  if (policy === "allow") return "success";
  if (policy === "ask") return "warning";
  return "destructive";
}

/** Compact Studio panel for a Digital Employee's Playbooks, Owned Triggers,
 *  Entity Watches, L0-L3 Trust Matrix, Safe Role Templates, and Scratchpad Tidy-up.
 *  Collapsed by default so mounting inside Manager settings triggers zero network calls
 *  until explicitly opened. */
export function DigitalEmployeeStudio({
  managerId,
  managerName,
  defaultOpen = false,
  collapsible = true,
  refreshToken = 0,
  focusTab = null,
  focusNonce = 0,
  onDataMutated,
}: {
  managerId: string;
  managerName: string;
  defaultOpen?: boolean;
  collapsible?: boolean;
  refreshToken?: number;
  focusTab?: StudioTab | null;
  focusNonce?: number;
  onDataMutated?: () => void;
}) {
  const id = useId();
  const { tx } = useWorkLocale();
  const [openState, setOpen] = useState(defaultOpen || !collapsible);
  const open = collapsible ? openState : true;
  const [tab, setTab] = useState<StudioTab>(focusTab ?? "playbooks");

  useEffect(() => {
    if (focusTab) {
      setTab(focusTab);
      if (collapsible) setOpen(true);
    }
  }, [focusTab, focusNonce, collapsible]);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const [playbooks, setPlaybooks] = useState<DigitalEmployeePlaybook[]>([]);
  const [triggers, setTriggers] = useState<OwnedTriggerBinding[]>([]);
  const [watches, setWatches] = useState<EntityWatchRecord[]>([]);
  const [policies, setPolicies] = useState<TrustPolicyRecord[]>([]);
  const [templates, setTemplates] = useState<RoleTemplateRecord[]>([]);

  // Playbook form + matcher state
  const [pbSlug, setPbSlug] = useState("");
  const [pbTitle, setPbTitle] = useState("");
  const [pbKeywords, setPbKeywords] = useState("");
  const [pbStakes, setPbStakes] = useState<StakesLevel>("medium");
  const [pbSop, setPbSop] = useState("");
  const [matchQuery, setMatchQuery] = useState("");
  const [matchResults, setMatchResults] = useState<MatchedPlaybook[] | null>(null);

  // Trigger bind form state
  const [triggerKind, setTriggerKind] = useState<TriggerKind>("schedule");
  const [triggerId, setTriggerId] = useState("");

  // Watch add form state
  const [watchKind, setWatchKind] = useState("pull_request");
  const [watchRef, setWatchRef] = useState("");
  const [watchFp, setWatchFp] = useState("");
  const [watchBots, setWatchBots] = useState("");

  // Trust policy add form state
  const [trustActionClass, setTrustActionClass] = useState("");
  const [trustStakes, setTrustStakes] = useState<StakesLevel>("medium");
  const [trustAutonomy, setTrustAutonomy] = useState<AutonomyLevel>("L1_confirm");

  // Scratchpad tidy-up state
  const [maxActive, setMaxActive] = useState("50");
  const [staleDays, setStaleDays] = useState("14");
  const [lastTidy, setLastTidy] = useState<ScratchpadTidyResult | null>(null);

  // Lazy-loaded Event Bus & Learning Proposals state
  const [events, setEvents] = useState<InboundEventLogRecord[] | null>(null);
  const [proposals, setProposals] = useState<LearningProposalRecord[] | null>(null);
  const proposalsLoadedRef = useRef(false);
  proposalsLoadedRef.current = proposals !== null;
  const [ruleOfThree, setRuleOfThree] = useState<RuleOfThreeResult | null>(null);
  const [reviewNotes, setReviewNotes] = useState<Record<string, string>>({});
  const [lpKind, setLpKind] = useState<LearningTargetKind>("playbook");
  const [lpRef, setLpRef] = useState("");
  const [lpTitle, setLpTitle] = useState("");
  const [lpRationale, setLpRationale] = useState("");
  const [lpProposed, setLpProposed] = useState("");

  // Lazy-loaded Inter-Employee Collaboration & Heartbeat state
  const [collabs, setCollabs] = useState<EmployeeCollabRequestRecord[] | null>(null);
  const [heartbeatRuns, setHeartbeatRuns] = useState<LedgerHeartbeatRunRecord[] | null>(null);
  const [lastHeartbeat, setLastHeartbeat] = useState<LedgerHeartbeatRunResult | null>(null);
  const [collabTo, setCollabTo] = useState("");
  const [collabKind, setCollabKind] = useState<CollabKind>("question");
  const [collabTier, setCollabTier] = useState<CallerTier>("manager");
  const [collabSubject, setCollabSubject] = useState("");
  const [collabReplies, setCollabReplies] = useState<Record<string, string>>({});
  const [hbSlaHours, setHbSlaHours] = useState("24");

  // Lazy-loaded Host Connector Credential Vault state
  const [credentials, setCredentials] = useState<HostConnectorCredentialRecord[] | null>(null);
  const [credKind, setCredKind] = useState("github");
  const [credName, setCredName] = useState("");
  const [credSecret, setCredSecret] = useState("");
  const [credPolicy, setCredPolicy] = useState<ActionPolicy>("ask");
  const [credManagers, setCredManagers] = useState(managerId);
  const [authResults, setAuthResults] = useState<Record<string, ConnectorAuthorizeResult>>({});

  useEffect(() => {
    setEvents(null);
    setProposals(null);
    setCollabs(null);
    setHeartbeatRuns(null);
    setLastTidy(null);
    setMatchResults(null);
    setRuleOfThree(null);
    setLastHeartbeat(null);
    setAuthResults({});
    setCredManagers(managerId);
    setNotice("");
    setError("");
  }, [managerId]);

  const autonomyLabel = (lvl: AutonomyLevel): string => {
    switch (lvl) {
      case "L0_suggest":
        return tx("L0 仅建议", "L0 Suggest");
      case "L1_confirm":
        return tx("L1 需确认（门禁）", "L1 Confirm (Gate)");
      case "L2_act_notify":
        return tx("L2 执行并通知", "L2 Act & Notify");
      case "L3_silent":
        return tx("L3 静默执行", "L3 Silent");
    }
  };

  const loadAll = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError("");
    try {
      const [pbs, trgs, wts, pols, tpls] = await Promise.all([
        listPlaybooks(managerId, signal),
        listOwnedTriggers(managerId, signal),
        listEntityWatches(managerId, signal),
        listTrustPolicies(managerId, signal),
        listRoleTemplates(signal),
      ]);
      if (signal?.aborted) return;
      setPlaybooks(pbs);
      setTriggers(trgs);
      setWatches(wts);
      setPolicies(pols);
      setTemplates(tpls);
    } catch (caught) {
      if (signal?.aborted) return;
      setError(errorText(caught));
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [managerId]);

  const loadEvents = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError("");
    try {
      const rows = await listInboundEvents(managerId, signal, { limit: 50 });
      if (signal?.aborted) return;
      setEvents(rows);
    } catch (caught) {
      if (signal?.aborted) return;
      setError(errorText(caught));
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [managerId]);

  const loadProposals = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError("");
    try {
      const rows = await listLearningProposals(managerId, signal, { limit: 100 });
      if (signal?.aborted) return;
      setProposals(rows);
    } catch (caught) {
      if (signal?.aborted) return;
      setError(errorText(caught));
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [managerId]);

  const loadCollabAndHeartbeat = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError("");
    try {
      const [reqRows, hbRows] = await Promise.all([
        listCollabRequests(managerId, signal, { limit: 50 }),
        listLedgerHeartbeatHistory(managerId, signal, { limit: 20 }),
      ]);
      if (signal?.aborted) return;
      setCollabs(reqRows);
      setHeartbeatRuns(hbRows);
    } catch (caught) {
      if (signal?.aborted) return;
      setError(errorText(caught));
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [managerId]);

  const loadCredentials = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError("");
    try {
      const rows = await listConnectorCredentials(signal, { limit: 100 });
      if (signal?.aborted) return;
      setCredentials(rows);
    } catch (caught) {
      if (signal?.aborted) return;
      setError(errorText(caught));
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    void loadAll(controller.signal);
    return () => controller.abort();
  }, [open, loadAll]);

  useEffect(() => {
    if (!open || refreshToken === 0) return;
    const controller = new AbortController();
    void (async () => {
      await loadAll(controller.signal);
      if (!controller.signal.aborted && proposalsLoadedRef.current) {
        await loadProposals(controller.signal);
      }
    })();
    return () => controller.abort();
  }, [open, refreshToken, loadAll, loadProposals]);

  useEffect(() => {
    if (!open || tab !== "events" || events !== null) return;
    const controller = new AbortController();
    void loadEvents(controller.signal);
    return () => controller.abort();
  }, [open, tab, events, loadEvents]);

  useEffect(() => {
    if (!open || tab !== "learning" || proposals !== null) return;
    const controller = new AbortController();
    void loadProposals(controller.signal);
    return () => controller.abort();
  }, [open, tab, proposals, loadProposals]);

  useEffect(() => {
    if (!open || tab !== "collab" || (collabs !== null && heartbeatRuns !== null)) return;
    const controller = new AbortController();
    void loadCollabAndHeartbeat(controller.signal);
    return () => controller.abort();
  }, [open, tab, collabs, heartbeatRuns, loadCollabAndHeartbeat]);

  useEffect(() => {
    if (!open || tab !== "vault" || credentials !== null) return;
    const controller = new AbortController();
    void loadCredentials(controller.signal);
    return () => controller.abort();
  }, [open, tab, credentials, loadCredentials]);

  const runMutation = async (fn: () => Promise<void>) => {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await fn();
    } catch (caught) {
      setError(errorText(caught));
    } finally {
      setBusy(false);
    }
  };

  const handleSavePlaybook = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!pbSlug.trim() || !pbTitle.trim()) return;
    await runMutation(async () => {
      await upsertPlaybook({
        manager_id: managerId,
        slug: pbSlug.trim(),
        title: pbTitle.trim(),
        trigger_keywords: pbKeywords.split(",").map((k) => k.trim()).filter(Boolean),
        sop_markdown: pbSop,
        stakes_level: pbStakes,
        enabled: true,
      });
      setPbSlug("");
      setPbTitle("");
      setPbKeywords("");
      setPbSop("");
      setNotice(tx("职责手册已保存。", "Playbook saved."));
      await loadAll();
      onDataMutated?.();
    });
  };

  const handleDeletePlaybook = async (playbookId: string) => {
    await runMutation(async () => {
      await deletePlaybook(playbookId);
      setNotice(tx("职责手册已删除。", "Playbook removed."));
      await loadAll();
      onDataMutated?.();
    });
  };

  const handleTestMatch = async () => {
    await runMutation(async () => {
      const res = await matchPlaybooks({ manager_id: managerId, query_text: matchQuery });
      setMatchResults(res.matches);
    });
  };

  const handleBindTrigger = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!triggerId.trim()) return;
    await runMutation(async () => {
      await bindOwnedTrigger({
        manager_id: managerId,
        trigger_kind: triggerKind,
        trigger_id: triggerId.trim(),
      });
      setTriggerId("");
      setNotice(tx("触发器已绑定。", "Trigger bound."));
      await loadAll();
    });
  };

  const handleUnbindTrigger = async (bindingId: string) => {
    await runMutation(async () => {
      await unbindOwnedTrigger(bindingId);
      setNotice(tx("触发器已解绑。", "Trigger unbound."));
      await loadAll();
    });
  };

  const handleCreateWatch = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!watchKind.trim() || !watchRef.trim()) return;
    await runMutation(async () => {
      await upsertEntityWatch({
        manager_id: managerId,
        entity_kind: watchKind.trim(),
        entity_ref: watchRef.trim(),
        last_fingerprint: watchFp.trim(),
        bot_allowlist: watchBots.split(",").map((b) => b.trim()).filter(Boolean),
      });
      setWatchRef("");
      setWatchFp("");
      setWatchBots("");
      setNotice(tx("实体盯防已保存。", "Entity watch saved."));
      await loadAll();
      onDataMutated?.();
    });
  };

  const handlePauseWatch = async (watchId: string) => {
    await runMutation(async () => {
      await transitionEntityWatch({
        watch_id: watchId,
        record_human_activity: true,
        actor: "operator",
        summary: "Paused via Studio",
      });
      setNotice(tx("已暂停盯防并切换为人工接管。", "Watch paused for human takeover."));
      await loadAll();
      onDataMutated?.();
    });
  };

  const handleResumeWatch = async (watchId: string, resetBreaker: boolean) => {
    await runMutation(async () => {
      await transitionEntityWatch({
        watch_id: watchId,
        target_state: "watching",
        clear_human_takeover: true,
        reset_attempts: resetBreaker,
        reason: resetBreaker ? "operator_reset_circuit_breaker" : "operator_resume",
      });
      setNotice(
        resetBreaker
          ? tx("已重置熔断并恢复盯防。", "Circuit breaker reset and watch resumed.")
          : tx("已恢复盯防。", "Watch resumed."),
      );
      await loadAll();
      onDataMutated?.();
    });
  };

  const applyWatchPreset = (preset: "github_pr" | "command_cli") => {
    if (preset === "github_pr") {
      setWatchKind("pull_request");
      setWatchRef("owner/repo#1");
      setWatchFp("");
      setWatchBots("github-actions[bot], dependabot[bot]");
      setNotice(
        tx(
          "已填充 GitHub PR 盯防预设，请确认实体引用后点击添加盯防。",
          "Loaded GitHub PR Watch preset. Adjust entity ref and click Add Watch.",
        ),
      );
    } else {
      setWatchKind("command");
      setWatchRef("cmd:health-check");
      setWatchFp("");
      setWatchBots("");
      setNotice(
        tx(
          "已填充 Command CLI 盯防预设，请确认命令引用后点击添加盯防。",
          "Loaded Command CLI Watch preset. Adjust command ref and click Add Watch.",
        ),
      );
    }
    setError("");
  };

  const handlePollWatchesNow = async () => {
    await runMutation(async () => {
      const res = await pollEntityWatchesNow(managerId);
      setNotice(
        tx(
          `巡检完成：共检查 ${res.polled} 项（变更 ${res.changed}，已结束 ${res.resolved}，暂停 ${res.paused}，跳过 ${res.skipped}，异常 ${res.errors}）。`,
          `Poll complete: checked ${res.polled} watch(es) (${res.changed} changed, ${res.resolved} resolved, ${res.paused} paused, ${res.skipped} skipped, ${res.errors} errors).`,
        ),
      );
      await loadAll();
      onDataMutated?.();
    });
  };

  const handleVerifyAndApproveWatch = async (watch: EntityWatchRecord) => {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const expected = watch.last_fingerprint.trim();
      if (!expected) {
        setError(
          tx(
            "当前盯防缺少指纹，无法执行指纹核验放行。",
            "Cannot verify gate: watch has no recorded fingerprint.",
          ),
        );
        return;
      }
      const verified = await verifyEntityWatchFingerprint(watch.watch_id, expected);
      if (!verified.verified || !verified.action_permitted) {
        await loadAll();
        setError(
          tx(
            "当前盯防状态不允许放行执行，请先核查实体状态。",
            "Watch state does not permit action execution; inspect watch state first.",
          ),
        );
        return;
      }
      await transitionEntityWatch({
        watch_id: watch.watch_id,
        target_state: "acting",
        fingerprint: verified.fingerprint,
        reason: "operator_verified_gate_approval",
      });
      setNotice(
        tx(
          `指纹 ${verified.fingerprint.slice(0, 12)} 核验通过，已放行执行。`,
          `Fingerprint ${verified.fingerprint.slice(0, 12)} verified; gate approved and watch transitioned to acting.`,
        ),
      );
      await loadAll();
      onDataMutated?.();
    } catch (caught) {
      const isDrift =
        caught instanceof V1Error
          ? caught.code === "fingerprint_drifted"
          : /fingerprint_drifted/i.test(String((caught as { message?: unknown })?.message ?? ""));
      if (isDrift) {
        await loadAll();
        onDataMutated?.();
        setError(
          tx(
            "上游指纹已漂移，旧审批卡已失效，请重新评审。",
            "Upstream fingerprint drifted; previous approval gate is stale — please re-review.",
          ),
        );
      } else {
        setError(errorText(caught));
      }
    } finally {
      setBusy(false);
    }
  };

  const handleAddTrustPolicy = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!trustActionClass.trim()) return;
    await runMutation(async () => {
      await setTrustPolicy({
        manager_id: managerId,
        action_class: trustActionClass.trim(),
        stakes_level: trustStakes,
        autonomy_level: trustAutonomy,
      });
      setTrustActionClass("");
      setNotice(tx("信任策略已保存。", "Trust policy saved."));
      await loadAll();
    });
  };

  const handleUpdateAutonomy = async (policy: TrustPolicyRecord, next: AutonomyLevel) => {
    await runMutation(async () => {
      await setTrustPolicy({
        manager_id: managerId,
        action_class: policy.action_class,
        stakes_level: policy.stakes_level,
        autonomy_level: next,
        auto_demote_threshold: policy.auto_demote_threshold,
      });
      await loadAll();
    });
  };

  const handleOutcome = async (actionClass: string, outcome: "approved" | "rejected") => {
    await runMutation(async () => {
      const res = await recordTrustOutcome({
        manager_id: managerId,
        action_class: actionClass,
        outcome,
      });
      setNotice(
        res.demoted
          ? tx(`已自动将 ${actionClass} 降级至 ${res.new_autonomy}。`, `Auto-demoted ${actionClass} to ${res.new_autonomy}.`)
          : res.reason,
      );
      await loadAll();
    });
  };

  const handleApplyTemplate = async (templateId: string) => {
    await runMutation(async () => {
      const res = await applyRoleTemplate({ manager_id: managerId, template_id: templateId });
      setNotice(
        tx(
          `已应用角色模板「${res.template.name}」（${res.playbooks.length} 份职责手册，${res.trust_policies.length} 条信任策略）。`,
          `Applied template "${res.template.name}" (${res.playbooks.length} playbooks, ${res.trust_policies.length} trust policies).`,
        ),
      );
      await loadAll();
      onDataMutated?.();
    });
  };

  const handleRunTidy = async () => {
    await runMutation(async () => {
      const res = await runScratchpadTidy({
        manager_id: managerId,
        max_active: Number(maxActive) || 50,
        stale_days: Number(staleDays) || 14,
        dry_run: false,
      });
      setLastTidy(res);
      setNotice(
        tx(
          `草稿整理完成：归档 ${res.archived_count} 条记录（批次 ${res.batch_id}）。`,
          `Tidy-up complete: archived ${res.archived_count} entries (batch ${res.batch_id}).`,
        ),
      );
    });
  };

  const handleUndoTidy = async () => {
    if (!lastTidy) return;
    await runMutation(async () => {
      const res = await undoScratchpadTidy({ batch_id: lastTidy.batch_id, manager_id: managerId });
      setLastTidy(null);
      setNotice(
        tx(
          `已撤销整理批次 ${res.batch_id}：恢复 ${res.restored_count} 条记录。`,
          `Undid tidy batch ${res.batch_id}: restored ${res.restored_count} entries.`,
        ),
      );
    });
  };

  const handleCreateProposal = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!lpRef.trim() || !lpTitle.trim() || !lpProposed.trim()) return;
    await runMutation(async () => {
      await createLearningProposal({
        manager_id: managerId,
        target_kind: lpKind,
        target_ref: lpRef.trim(),
        title: lpTitle.trim(),
        rationale: lpRationale.trim(),
        proposed_content: lpProposed,
      });
      setLpRef("");
      setLpTitle("");
      setLpRationale("");
      setLpProposed("");
      setNotice(tx("学习提案已提交等待 Diff 审批。", "Learning proposal queued for Diff review."));
      await loadProposals();
      onDataMutated?.();
    });
  };

  const handleDecideProposal = async (proposalId: string, decision: "approve" | "reject") => {
    await runMutation(async () => {
      const res = await decideLearningProposal({
        proposal_id: proposalId,
        decision,
        reviewer_note: (reviewNotes[proposalId] || "").trim(),
      });
      if (res.applied_playbook) {
        setNotice(
          tx(
            `已批准并生效职责手册「${res.applied_playbook.slug}」（v${res.applied_playbook.version}）。`,
            `Approved & applied Playbook "${res.applied_playbook.slug}" (v${res.applied_playbook.version}).`,
          ),
        );
        await loadAll();
      } else if (res.ready_for_vault_apply) {
        setNotice(
          tx(
            `已批准知识笔记提案 ${proposalId}（可提交知识库 Diff 应用）。`,
            `Approved knowledge-note proposal ${proposalId} (ready for vault Diff apply).`,
          ),
        );
      } else {
        setNotice(
          tx(
            `提案 ${proposalId} 已标记为 ${res.proposal.status}。`,
            `Proposal ${proposalId} marked ${res.proposal.status}.`,
          ),
        );
      }
      await loadProposals();
      onDataMutated?.();
    });
  };

  const handleDetectRuleOfThree = async () => {
    await runMutation(async () => {
      const res = await detectRuleOfThree({ manager_id: managerId, threshold: 3 });
      setRuleOfThree(res);
      setNotice(
        res.candidates.length === 0
          ? tx(
              `三次法则检测：扫描 ${res.scanned_count} 条提案，暂无达到提升阈值的候选。`,
              `Rule of Three: 0 promotion candidates across ${res.scanned_count} proposals.`,
            )
          : tx(
              `三次法则检测：发现 ${res.candidates.length} 项可升级为确定性规则的候选。`,
              `Rule of Three: found ${res.candidates.length} candidate(s) ready for deterministic rule promotion.`,
            ),
      );
    });
  };

  const handleSendCollab = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!collabTo.trim() || !collabSubject.trim()) return;
    await runMutation(async () => {
      const res = await sendCollabRequest({
        from_manager_id: managerId,
        to_manager_id: collabTo.trim(),
        collab_kind: collabKind,
        caller_tier: collabTier,
        subject: collabSubject.trim(),
      });
      setCollabTo("");
      setCollabSubject("");
      setNotice(
        res.wakes_target
          ? tx(
              `已向 ${res.request.to_manager_id} 发送 ${res.request.collab_kind}（${res.request.collab_id}）。`,
              `Sent ${res.request.collab_kind} (${res.request.collab_id}) to ${res.request.to_manager_id}.`,
            )
          : tx(
              `已记录状态同步（${res.request.collab_id}），未唤醒 ${res.request.to_manager_id}。`,
              `Logged status (${res.request.collab_id}) without waking ${res.request.to_manager_id}.`,
            ),
      );
      await loadCollabAndHeartbeat();
    });
  };

  const handleRespondCollab = async (collabId: string, state: "answered" | "accepted" | "rejected") => {
    await runMutation(async () => {
      await respondCollabRequest({
        collab_id: collabId,
        state,
        response_text: (collabReplies[collabId] || "").trim(),
      });
      setNotice(tx(`协作请求 ${collabId} 已标记为 ${state}。`, `Collaboration ${collabId} marked ${state}.`));
      await loadCollabAndHeartbeat();
    });
  };

  const handleRunHeartbeat = async () => {
    await runMutation(async () => {
      const res = await runLedgerHeartbeat({
        manager_id: managerId,
        sla_hours: Number(hbSlaHours) || 24,
        persist: true,
      });
      setLastHeartbeat(res);
      setNotice(
        res.outcome === "HEARTBEAT_OK"
          ? tx(
              `HEARTBEAT_OK：已扫描 ${res.scanned_count} 条活跃事项，无超时项（静默）。`,
              `HEARTBEAT_OK: scanned ${res.scanned_count} active item(s), zero overdue (quiet).`,
            )
          : tx(
              `ESCALATED：${res.escalated_count} 条超时事项需要关注。`,
              `ESCALATED: ${res.escalated_count} overdue item(s) require attention.`,
            ),
      );
      await loadCollabAndHeartbeat();
    });
  };

  const handleUpsertCredential = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!credKind.trim() || !credName.trim() || !credSecret.trim()) return;
    await runMutation(async () => {
      const saved = await upsertConnectorCredential({
        connector_kind: credKind.trim(),
        display_name: credName.trim(),
        secret: credSecret,
        action_policy: credPolicy,
        allowed_managers: credManagers.split(",").map((m) => m.trim()).filter(Boolean),
      });
      setCredName("");
      setCredSecret("");
      setNotice(
        tx(
          `已保存宿主凭据「${saved.display_name}」（${saved.secret_hint}）。`,
          `Stored host credential "${saved.display_name}" (${saved.secret_hint}).`,
        ),
      );
      await loadCredentials();
    });
  };

  const handleDeleteCredential = async (credentialId: string) => {
    await runMutation(async () => {
      await deleteConnectorCredential(credentialId);
      setNotice(tx(`已删除宿主凭据 ${credentialId}。`, `Deleted host credential ${credentialId}.`));
      await loadCredentials();
    });
  };

  const handleAuthorizeCredential = async (credentialId: string) => {
    await runMutation(async () => {
      const res = await authorizeConnectorCredential({
        credential_id: credentialId,
        manager_id: managerId,
      });
      setAuthResults((prev) => ({ ...prev, [credentialId]: res }));
      setNotice(
        tx(
          `${managerId} 访问检查结果：${res.decision.toUpperCase()}（${res.reason}）。`,
          `Access check for ${managerId}: ${res.decision.toUpperCase()} (${res.reason}).`,
        ),
      );
    });
  };

  const tabs: Array<{ key: StudioTab; label: string; count?: number }> = [
    { key: "playbooks", label: tx("职责手册", "Playbooks"), count: playbooks.length },
    { key: "memory", label: tx("运行记忆", "Bot Memory") },
    { key: "triggers", label: tx("触发器", "Triggers"), count: triggers.length },
    { key: "watches", label: tx("实体盯防", "Watches"), count: watches.length },
    { key: "trust", label: tx("信任矩阵", "Trust Matrix"), count: policies.length },
    { key: "templates", label: tx("角色模板", "Role Templates"), count: templates.length },
    { key: "scratchpad", label: tx("草稿整理", "Scratchpad Tidy") },
    { key: "events", label: tx("事件总线", "Event Bus"), count: events?.length },
    { key: "learning", label: tx("学习提案", "Learning Proposals"), count: proposals?.length },
    { key: "collab", label: tx("协作与心跳", "Collab & Heartbeat"), count: collabs?.length },
    { key: "vault", label: tx("宿主凭据库", "Connector Vault"), count: credentials?.length },
    { key: "warroom", label: tx("值班三诊", "Oncall War-Room") },
    { key: "brief", label: tx("会前简报", "Pre-Meeting Brief") },
    { key: "blueprint", label: tx("蓝图导入/导出", "Portable Blueprint") },
  ];

  return (
    <div className={collapsible ? "mt-3 border-t border-border pt-3" : ""}>
      {collapsible && (
        <div className="flex flex-wrap items-center justify-between gap-2">
          <Button
            type="button"
            size="sm"
            variant="outline"
            data-studio-toggle=""
            aria-expanded={open}
            aria-controls={`${id}-studio`}
            onClick={() => setOpen((v) => !v)}
          >
            {open ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
            <Sparkles className="h-3.5 w-3.5" />
            {tx("Bot 工作台", "Bot Studio")}
          </Button>
          {open && (
            <span className="text-xs text-muted-foreground">
              {managerName} ({managerId})
            </span>
          )}
        </div>
      )}

      {open && (
        <Card id={`${id}-studio`} className={collapsible ? "mt-2" : ""}>
          <CardContent className="space-y-3 p-3">
            <div
              className="flex flex-wrap gap-1 border-b border-border pb-2"
              role="tablist"
              aria-label={tx("Bot 工作台分区", "Bot Studio sections")}
            >
              {tabs.map((item) => (
                <Button
                  key={item.key}
                  type="button"
                  role="tab"
                  data-studio-tab={item.key}
                  size="sm"
                  aria-selected={tab === item.key}
                  variant={tab === item.key ? "default" : "ghost"}
                  onClick={() => setTab(item.key)}
                >
                  {item.label}
                  {item.count !== undefined && (
                    <span className="ml-1 text-xs opacity-80">({item.count})</span>
                  )}
                </Button>
              ))}
            </div>

            {loading && (
              <p role="status" className="text-xs text-muted-foreground">
                {tx("正在加载 Bot 状态…", "Loading Bot studio state…")}
              </p>
            )}
            {error && (
              <StudioBanner
                tone="error"
                role="alert"
                dismissLabel={tx("关闭错误提示", "Dismiss error")}
                onDismiss={() => setError("")}
              >
                {error}
              </StudioBanner>
            )}
            {notice && (
              <StudioBanner
                tone="info"
                role="status"
                dismissLabel={tx("关闭状态提示", "Dismiss notice")}
                onDismiss={() => setNotice("")}
              >
                {notice}
              </StudioBanner>
            )}

            {tab === "playbooks" && (
              <div className="space-y-3">
                {playbooks.length === 0 ? (
                  <p className="text-xs text-muted-foreground">
                    {tx(
                      "暂无按需职责手册。可在下方新增，或直接套用角色模板。",
                      "No on-demand Playbooks yet. Add one below or apply a Role Template.",
                    )}
                  </p>
                ) : (
                  <ul className="space-y-2">
                    {playbooks.map((pb) => (
                      <li key={pb.playbook_id} className="flex flex-wrap items-start justify-between gap-2 rounded-md border border-border p-2">
                        <div className="min-w-0 space-y-1">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className="text-sm font-medium">{pb.title}</span>
                            <code className="text-xs text-muted-foreground">{pb.slug}</code>
                            <Badge variant={stakesVariant(pb.stakes_level)}>{pb.stakes_level}</Badge>
                            <Badge variant="outline">v{pb.version}</Badge>
                            {!pb.enabled && <Badge variant="outline">{tx("已停用", "disabled")}</Badge>}
                          </div>
                          {pb.trigger_keywords.length > 0 && (
                            <p className="text-xs text-muted-foreground">
                              {tx("触发关键词：", "Keywords: ")}
                              {pb.trigger_keywords.join(", ")}
                            </p>
                          )}
                        </div>
                        <Button
                          type="button"
                          size="sm"
                          variant="ghost"
                          disabled={busy}
                          aria-label={tx(`删除职责手册 ${pb.slug}`, `Delete playbook ${pb.slug}`)}
                          onClick={() => void handleDeletePlaybook(pb.playbook_id)}
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </Button>
                      </li>
                    ))}
                  </ul>
                )}

                <form className="grid gap-2 rounded-md border border-border p-2 sm:grid-cols-2" onSubmit={(e) => void handleSavePlaybook(e)}>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-pb-slug`}>{tx("标识（Slug）", "Slug")}</label>
                    <Input id={`${id}-pb-slug`} value={pbSlug} onChange={(e) => setPbSlug(e.target.value)} placeholder="incident-triage" />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-pb-title`}>{tx("标题", "Title")}</label>
                    <Input
                      id={`${id}-pb-title`}
                      value={pbTitle}
                      onChange={(e) => setPbTitle(e.target.value)}
                      placeholder={tx("异常告警分诊", "Incident Triage")}
                    />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-pb-kw`}>
                      {tx("触发关键词（逗号分隔）", "Trigger keywords (comma-separated)")}
                    </label>
                    <Input id={`${id}-pb-kw`} value={pbKeywords} onChange={(e) => setPbKeywords(e.target.value)} placeholder="alert, 5xx, timeout" />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-pb-stakes`}>{tx("风险等级", "Stakes")}</label>
                    <select id={`${id}-pb-stakes`} className={SELECT} value={pbStakes} onChange={(e) => setPbStakes(e.target.value as StakesLevel)}>
                      {STAKES_LEVELS.map((s) => <option key={s} value={s}>{s}</option>)}
                    </select>
                  </div>
                  <div className="sm:col-span-2">
                    <label className={LABEL} htmlFor={`${id}-pb-sop`}>{tx("操作规程（SOP Markdown）", "SOP Markdown")}</label>
                    <textarea
                      id={`${id}-pb-sop`}
                      rows={2}
                      className="w-full rounded-md border border-input bg-transparent p-2 text-xs text-foreground"
                      value={pbSop}
                      onChange={(e) => setPbSop(e.target.value)}
                      placeholder={tx("1. 检查错误日志与近期变更…", "1. Inspect error logs...")}
                    />
                  </div>
                  <div className="sm:col-span-2">
                    <Button type="submit" size="sm" disabled={busy || !pbSlug.trim() || !pbTitle.trim()}>
                      {tx("保存职责手册", "Save Playbook")}
                    </Button>
                  </div>
                </form>

                <div className="space-y-2 rounded-md border border-border p-2">
                  <label className={LABEL} htmlFor={`${id}-pb-match`}>
                    {tx("测试职责手册按需匹配器", "Test on-demand Playbook matcher")}
                  </label>
                  <div className="flex gap-2">
                    <Input
                      id={`${id}-pb-match`}
                      value={matchQuery}
                      onChange={(e) => setMatchQuery(e.target.value)}
                      placeholder={tx("输入示例告警或 PR 消息以测试命中…", "Type a sample incoming alert or PR query…")}
                    />
                    <Button type="button" size="sm" variant="outline" disabled={busy || !matchQuery.trim()} onClick={() => void handleTestMatch()}>
                      {tx("测试匹配", "Match")}
                    </Button>
                  </div>
                  {matchResults !== null && (
                    <p className="text-xs text-muted-foreground">
                      {matchResults.length === 0
                        ? tx("未命中任何职责手册。", "No playbooks matched this query.")
                        : tx(
                            `命中 ${matchResults.length} 份：${matchResults.map((m) => `${m.playbook.slug}（得分 ${m.score}）`).join("，")}`,
                            `Matched ${matchResults.length}: ${matchResults.map((m) => `${m.playbook.slug} (score ${m.score})`).join(", ")}`,
                          )}
                    </p>
                  )}
                </div>
              </div>
            )}

            {tab === "memory" && (
              <BotMemoryPanel managerId={managerId} managerName={managerName} />
            )}

            {tab === "triggers" && (
              <div className="space-y-3">
                {triggers.length === 0 ? (
                  <p className="text-xs text-muted-foreground">
                    {tx("当前 Bot 尚未绑定任何定时任务或 Webhook。", "No schedules or webhooks bound to this Bot.")}
                  </p>
                ) : (
                  <ul className="space-y-2">
                    {triggers.map((trg) => (
                      <li key={trg.binding_id} className="flex items-center justify-between gap-2 rounded-md border border-border p-2">
                        <div className="flex items-center gap-2">
                          <Badge variant="outline">{trg.trigger_kind}</Badge>
                          <code className="text-xs">{trg.trigger_id}</code>
                        </div>
                        <Button
                          type="button"
                          size="sm"
                          variant="ghost"
                          disabled={busy}
                          onClick={() => void handleUnbindTrigger(trg.binding_id)}
                        >
                          {tx("解绑", "Unbind")}
                        </Button>
                      </li>
                    ))}
                  </ul>
                )}

                <form className="flex flex-wrap items-end gap-2 rounded-md border border-border p-2" onSubmit={(e) => void handleBindTrigger(e)}>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-trg-kind`}>{tx("类型", "Kind")}</label>
                    <select id={`${id}-trg-kind`} className={SELECT} value={triggerKind} onChange={(e) => setTriggerKind(e.target.value as TriggerKind)}>
                      <option value="schedule">schedule</option>
                      <option value="webhook">webhook</option>
                    </select>
                  </div>
                  <div className="min-w-[12rem] flex-1">
                    <label className={LABEL} htmlFor={`${id}-trg-id`}>{tx("触发器 ID", "Trigger ID")}</label>
                    <Input id={`${id}-trg-id`} value={triggerId} onChange={(e) => setTriggerId(e.target.value)} placeholder="sched-nightly or wh-github-pr" />
                  </div>
                  <Button type="submit" size="sm" disabled={busy || !triggerId.trim()}>
                    {tx("绑定触发器", "Bind Trigger")}
                  </Button>
                </form>
              </div>
            )}

            {tab === "watches" && (
              <div className="space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border/80 bg-muted/20 p-2">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="text-xs font-medium text-muted-foreground">
                      {tx("快捷预设：", "Quick Presets:")}
                    </span>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      data-watch-preset="github_pr"
                      disabled={busy}
                      onClick={() => applyWatchPreset("github_pr")}
                    >
                      {tx("GitHub PR 盯防", "GitHub PR Watch")}
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      data-watch-preset="command_cli"
                      disabled={busy}
                      onClick={() => applyWatchPreset("command_cli")}
                    >
                      {tx("Command CLI 盯防", "Command CLI Watch")}
                    </Button>
                  </div>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    data-watch-poll-now=""
                    disabled={busy || loading}
                    onClick={() => void handlePollWatchesNow()}
                  >
                    <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                    {tx("立即巡检", "Poll Now")}
                  </Button>
                </div>

                {watches.length === 0 ? (
                  <p className="text-xs text-muted-foreground">
                    {tx("暂无活跃实体盯防。", "No active Entity Watches.")}
                  </p>
                ) : (
                  <ul className="space-y-2">
                    {watches.map((w) => (
                      <li key={w.watch_id} className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border p-2">
                        <div className="space-y-1">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <Badge variant="outline">{w.entity_kind}</Badge>
                            <span className="text-sm font-medium">{w.entity_ref}</span>
                            <Badge variant={watchStateVariant(w.state)}>{w.state}</Badge>
                            <Badge variant="outline">
                              {tx(`尝试 ${w.attempt_count}/${w.max_attempts}`, `attempts ${w.attempt_count}/${w.max_attempts}`)}
                            </Badge>
                            {w.human_takeover && (
                              <Badge variant="warning">{tx("人工接管", "human takeover")}</Badge>
                            )}
                            {w.state === "circuit_broken" && (
                              <Badge variant="destructive">{tx("3次熔断", "3-strike breaker")}</Badge>
                            )}
                          </div>
                          {w.last_fingerprint && (
                            <p className="font-mono text-xs text-muted-foreground">
                              {tx("指纹：", "fingerprint: ")}
                              {w.last_fingerprint}
                            </p>
                          )}
                        </div>
                        <div className="flex flex-wrap gap-1">
                          {w.state === "waiting_gate" && (
                            <Button
                              type="button"
                              size="sm"
                              data-watch-verify-approve={w.watch_id}
                              disabled={busy}
                              onClick={() => void handleVerifyAndApproveWatch(w)}
                            >
                              <ShieldCheck className="h-3.5 w-3.5" aria-hidden="true" />
                              {tx("指纹核验并放行", "Verify Fingerprint & Approve")}
                            </Button>
                          )}
                          {w.state !== "human_takeover_paused" && w.state !== "resolved" && (
                            <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void handlePauseWatch(w.watch_id)}>
                              <Pause className="h-3.5 w-3.5" /> {tx("暂停", "Pause")}
                            </Button>
                          )}
                          {w.state === "human_takeover_paused" && (
                            <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void handleResumeWatch(w.watch_id, false)}>
                              <Play className="h-3.5 w-3.5" /> {tx("恢复", "Resume")}
                            </Button>
                          )}
                          {w.state === "circuit_broken" && (
                            <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void handleResumeWatch(w.watch_id, true)}>
                              <RotateCcw className="h-3.5 w-3.5" /> {tx("重置熔断", "Reset breaker")}
                            </Button>
                          )}
                        </div>
                      </li>
                    ))}
                  </ul>
                )}

                <form className="grid gap-2 rounded-md border border-border p-2 sm:grid-cols-2" onSubmit={(e) => void handleCreateWatch(e)}>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-w-kind`}>{tx("实体类型", "Entity kind")}</label>
                    <Input id={`${id}-w-kind`} value={watchKind} onChange={(e) => setWatchKind(e.target.value)} placeholder="pull_request" />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-w-ref`}>{tx("实体引用", "Entity ref")}</label>
                    <Input id={`${id}-w-ref`} value={watchRef} onChange={(e) => setWatchRef(e.target.value)} placeholder="org/repo#42" />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-w-fp`}>{tx("状态指纹（SHA / 摘要）", "Fingerprint (SHA / digest)")}</label>
                    <Input id={`${id}-w-fp`} value={watchFp} onChange={(e) => setWatchFp(e.target.value)} placeholder="abc1234" />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-w-bots`}>{tx("机器人白名单（逗号分隔）", "Bot allowlist (comma-separated)")}</label>
                    <Input id={`${id}-w-bots`} value={watchBots} onChange={(e) => setWatchBots(e.target.value)} placeholder="github-actions[bot]" />
                  </div>
                  <div className="sm:col-span-2">
                    <Button type="submit" size="sm" disabled={busy || !watchKind.trim() || !watchRef.trim()}>
                      {tx("添加盯防", "Add Watch")}
                    </Button>
                  </div>
                </form>
              </div>
            )}

            {tab === "trust" && (
              <div className="space-y-3">
                <p className="text-xs text-muted-foreground">
                  {tx(
                    "高风险（high）与致命风险（critical）动作无论信任等级如何提升，始终强制收口为 L1 门禁确认。",
                    "High and critical stakes always require L1 Gate confirmation regardless of trust promotion.",
                  )}
                </p>
                {policies.length === 0 ? (
                  <p className="text-xs text-muted-foreground">
                    {tx("尚未配置信任策略。", "No trust policies configured yet.")}
                  </p>
                ) : (
                  <ul className="space-y-2">
                    {policies.map((pol) => (
                      <li key={pol.policy_id} className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border p-2">
                        <div className="space-y-1">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <code className="text-xs font-medium">{pol.action_class}</code>
                            <Badge variant={stakesVariant(pol.stakes_level)}>{pol.stakes_level}</Badge>
                            <Badge variant="outline">
                              {tx(`生效：${pol.decision.effective_autonomy}`, `effective: ${pol.decision.effective_autonomy}`)}
                            </Badge>
                            {pol.decision.clamped_by_stakes && (
                              <Badge variant="warning">{tx("已限制为 L1 门禁", "clamped to L1 Gate")}</Badge>
                            )}
                          </div>
                          <p className="text-xs text-muted-foreground">
                            {tx(
                              `+${pol.consecutive_successes} 次通过 · -${pol.consecutive_rejections}/${pol.auto_demote_threshold} 自动降级`,
                              `+${pol.consecutive_successes} ok · -${pol.consecutive_rejections}/${pol.auto_demote_threshold} auto-demote`,
                            )}
                          </p>
                        </div>
                        <div className="flex flex-wrap items-center gap-1.5">
                          <select
                            aria-label={tx(`${pol.action_class} 的自治等级`, `Autonomy level for ${pol.action_class}`)}
                            className={SELECT}
                            value={pol.autonomy_level}
                            disabled={busy}
                            onChange={(e) => void handleUpdateAutonomy(pol, e.target.value as AutonomyLevel)}
                          >
                            {AUTONOMY_LEVELS.map((lvl) => (
                              <option key={lvl} value={lvl}>{autonomyLabel(lvl)}</option>
                            ))}
                          </select>
                          <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => void handleOutcome(pol.action_class, "approved")}>
                            {tx("+通过", "+OK")}
                          </Button>
                          <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => void handleOutcome(pol.action_class, "rejected")}>
                            {tx("-驳回", "-Reject")}
                          </Button>
                        </div>
                      </li>
                    ))}
                  </ul>
                )}

                <form className="flex flex-wrap items-end gap-2 rounded-md border border-border p-2" onSubmit={(e) => void handleAddTrustPolicy(e)}>
                  <div className="min-w-[10rem] flex-1">
                    <label className={LABEL} htmlFor={`${id}-tp-class`}>{tx("动作类别", "Action class")}</label>
                    <Input id={`${id}-tp-class`} value={trustActionClass} onChange={(e) => setTrustActionClass(e.target.value)} placeholder="code_fix_push" />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-tp-stakes`}>{tx("风险等级", "Stakes")}</label>
                    <select id={`${id}-tp-stakes`} className={SELECT} value={trustStakes} onChange={(e) => setTrustStakes(e.target.value as StakesLevel)}>
                      {STAKES_LEVELS.map((s) => <option key={s} value={s}>{s}</option>)}
                    </select>
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-tp-lvl`}>{tx("自治等级", "Autonomy")}</label>
                    <select id={`${id}-tp-lvl`} className={SELECT} value={trustAutonomy} onChange={(e) => setTrustAutonomy(e.target.value as AutonomyLevel)}>
                      {AUTONOMY_LEVELS.map((lvl) => <option key={lvl} value={lvl}>{autonomyLabel(lvl)}</option>)}
                    </select>
                  </div>
                  <Button type="submit" size="sm" disabled={busy || !trustActionClass.trim()}>
                    {tx("保存策略", "Set Policy")}
                  </Button>
                </form>
              </div>
            )}

            {tab === "templates" && (
              <div className="space-y-2">
                {templates.length === 0 ? (
                  <p className="text-xs text-muted-foreground">
                    {tx("暂无可用角色模板。", "No role templates available.")}
                  </p>
                ) : (
                  templates.map((tpl) => (
                    <div key={tpl.template_id} className="flex flex-wrap items-start justify-between gap-2 rounded-md border border-border p-2">
                      <div className="min-w-0 flex-1 space-y-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <Shield className="h-3.5 w-3.5 text-muted-foreground" />
                          <span className="text-sm font-medium">{tpl.name}</span>
                          <code className="text-xs text-muted-foreground">{tpl.template_id}</code>
                          {tpl.read_only && <Badge variant="outline">{tx("只读", "read-only")}</Badge>}
                        </div>
                        <p className="text-xs text-muted-foreground">{tpl.summary}</p>
                        <p className="text-xs text-muted-foreground">
                          {tx(
                            `包含 ${tpl.playbooks.length} 份职责手册与 ${tpl.trust_policies.length} 条信任策略。`,
                            `Includes ${tpl.playbooks.length} playbooks & ${tpl.trust_policies.length} trust policies.`,
                          )}
                        </p>
                      </div>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={busy}
                        onClick={() => void handleApplyTemplate(tpl.template_id)}
                      >
                        {tx("应用模板", "Apply template")}
                      </Button>
                    </div>
                  ))
                )}
              </div>
            )}

            {tab === "scratchpad" && (
              <div className="space-y-3">
                <p className="text-xs text-muted-foreground">
                  {tx(
                    "零工具受限草稿整理仅归档当前 Bot 临时工作草稿中的重复、过期或超额未置顶条目，绝不触碰权威知识库与职责手册。",
                    "Bounded zero-tool Tidy-up archives duplicate, stale, or excess unpinned entries strictly inside this Bot's ephemeral working scratchpad. Authoritative vault notes and Playbooks are never touched.",
                  )}
                </p>
                <div className="flex flex-wrap items-end gap-2">
                  <div>
                    <label className={LABEL} htmlFor={`${id}-sp-max`}>{tx("最大活跃条数", "Max active")}</label>
                    <Input id={`${id}-sp-max`} type="number" min={0} max={500} value={maxActive} onChange={(e) => setMaxActive(e.target.value)} className="w-24" />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-sp-days`}>{tx("过期天数", "Stale days")}</label>
                    <Input id={`${id}-sp-days`} type="number" min={0} max={365} value={staleDays} onChange={(e) => setStaleDays(e.target.value)} className="w-24" />
                  </div>
                  <Button type="button" size="sm" disabled={busy} onClick={() => void handleRunTidy()}>
                    {tx("执行整理", "Run Tidy-up")}
                  </Button>
                  {lastTidy && (
                    <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void handleUndoTidy()}>
                      <RotateCcw className="h-3.5 w-3.5" /> {tx("撤销上次整理", "Undo last tidy")}
                    </Button>
                  )}
                </div>
                {lastTidy && (
                  <p className="font-mono text-xs text-muted-foreground">
                    {tx(
                      `批次 ${lastTidy.batch_id}：已归档 ${lastTidy.archived_count} 条（活跃 ${lastTidy.total_active_before} → ${lastTidy.total_active_after}）`,
                      `Batch ${lastTidy.batch_id}: archived ${lastTidy.archived_count} (${lastTidy.total_active_before} → ${lastTidy.total_active_after} active)`,
                    )}
                  </p>
                )}
              </div>
            )}

            {tab === "events" && (
              <div className="space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="text-xs text-muted-foreground">
                    {tx(
                      "覆盖渠道、Webhook、GitHub、定时任务与消息流的统一入站事件审计日志。",
                      "Unified InboundEvent audit log across channels, webhooks, GitHub, schedules, and message streams.",
                    )}
                  </p>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={loading || busy}
                    onClick={() => void loadEvents()}
                  >
                    <RefreshCw className="h-3.5 w-3.5" /> {tx("刷新", "Refresh")}
                  </Button>
                </div>
                {!events || events.length === 0 ? (
                  <p className="text-xs text-muted-foreground">
                    {tx("该 Bot 暂无入站事件记录。", "No inbound events recorded for this Bot yet.")}
                  </p>
                ) : (
                  <ul className="space-y-2">
                    {events.map((ev) => (
                      <li key={ev.event_id} className="space-y-1 rounded-md border border-border p-2">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <Badge variant="outline">{ev.source_kind}</Badge>
                          <Badge variant={decisionVariant(ev.decision)}>{ev.decision}</Badge>
                          {ev.subject_key && <code className="text-xs font-medium">{ev.subject_key}</code>}
                          {ev.is_self_bot && <Badge variant="destructive">{tx("自发机器人", "self-bot")}</Badge>}
                          {ev.author_id && (
                            <span className="text-xs text-muted-foreground">
                              {tx(`来源 ${ev.author_id}`, `by ${ev.author_id}`)}
                            </span>
                          )}
                        </div>
                        <p className="font-mono text-[11px] text-muted-foreground">
                          dedupe: {ev.dedupe_key}
                          {ev.watch_id ? ` · watch: ${ev.watch_id}` : ""}
                        </p>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            )}

            {tab === "learning" && (
              <div className="space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="text-xs text-muted-foreground">
                    {tx(
                      "基于 Diff 门禁的自学习提案。职责手册修改生效前校验基线 SHA-256；知识笔记变更绝不绕过知识库 Diff 审批。",
                      "Diff-gated self-learning proposals. Playbook changes verify base SHA-256 before applying; knowledge notes never bypass vault Diff review.",
                    )}
                  </p>
                  <div className="flex flex-wrap gap-1.5">
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={loading || busy}
                      onClick={() => void handleDetectRuleOfThree()}
                    >
                      {tx("三次法则检测", "Rule of Three Check")}
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={loading || busy}
                      onClick={() => void loadProposals()}
                    >
                      <RefreshCw className="h-3.5 w-3.5" /> {tx("刷新", "Refresh")}
                    </Button>
                  </div>
                </div>
                {ruleOfThree && (
                  <div className="space-y-1 rounded-md border border-border p-2">
                    <p className="text-xs font-medium">
                      {tx(
                        `三次法则候选（阈值 ≥ ${ruleOfThree.threshold}，已扫描 ${ruleOfThree.scanned_count} 条）`,
                        `Rule of Three Candidates (threshold ≥ ${ruleOfThree.threshold}, scanned ${ruleOfThree.scanned_count})`,
                      )}
                    </p>
                    {ruleOfThree.candidates.length === 0 ? (
                      <p className="text-xs text-muted-foreground">
                        {tx("暂无达到阈值的重复纠偏模式。", "No repeated correction patterns reached threshold yet.")}
                      </p>
                    ) : (
                      <ul className="space-y-1">
                        {ruleOfThree.candidates.map((cand) => (
                          <li key={`${cand.manager_id}:${cand.target_kind}:${cand.normalized_tag}`} className="flex flex-wrap items-center gap-1.5 text-xs">
                            <Badge variant="warning">{cand.count}x</Badge>
                            <Badge variant="outline">{cand.target_kind}</Badge>
                            <code>{cand.normalized_tag}</code>
                            <Badge variant="success">{cand.recommendation}</Badge>
                          </li>
                        ))}
                      </ul>
                    )}
                  </div>
                )}
                {!proposals || proposals.length === 0 ? (
                  <p className="text-xs text-muted-foreground">
                    {tx("暂无学习提案。", "No learning proposals yet.")}
                  </p>
                ) : (
                  <ul className="space-y-2">
                    {proposals.map((prop) => (
                      <li key={prop.proposal_id} className="space-y-2 rounded-md border border-border p-2">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className="text-sm font-medium">{prop.title}</span>
                            <Badge variant="outline">{prop.target_kind}</Badge>
                            <code className="text-xs text-muted-foreground">{prop.target_ref}</code>
                            <Badge variant={proposalStatusVariant(prop.status)}>{prop.status}</Badge>
                          </div>
                          {prop.base_sha256 && (
                            <code className="text-[11px] text-muted-foreground">
                              base: {prop.base_sha256.slice(0, 12)}
                            </code>
                          )}
                        </div>
                        {prop.rationale && (
                          <p className="text-xs text-muted-foreground">{prop.rationale}</p>
                        )}
                        {prop.proposed_diff && (
                          <pre className="max-h-40 overflow-auto rounded bg-muted/50 p-2 font-mono text-[11px] leading-snug">
                            {prop.proposed_diff}
                          </pre>
                        )}
                        {prop.reviewer_note && prop.status !== "pending" && (
                          <p className="text-xs text-muted-foreground">
                            {tx("审批备注：", "Reviewer note: ")}
                            {prop.reviewer_note}
                          </p>
                        )}
                        {prop.status === "pending" && (
                          <div className="flex flex-wrap items-center gap-2">
                            <Input
                              aria-label={tx(`提案 ${prop.proposal_id} 的审批备注`, `Reviewer note for ${prop.proposal_id}`)}
                              value={reviewNotes[prop.proposal_id] || ""}
                              onChange={(e) =>
                                setReviewNotes((prev) => ({ ...prev, [prop.proposal_id]: e.target.value }))
                              }
                              placeholder={tx("可选审批备注…", "Optional reviewer note…")}
                              className="h-8 min-w-[12rem] flex-1 text-xs"
                            />
                            <Button
                              type="button"
                              size="sm"
                              disabled={busy}
                              onClick={() => void handleDecideProposal(prop.proposal_id, "approve")}
                            >
                              <Check className="h-3.5 w-3.5" /> {tx("批准", "Approve")}
                            </Button>
                            <Button
                              type="button"
                              size="sm"
                              variant="outline"
                              disabled={busy}
                              onClick={() => void handleDecideProposal(prop.proposal_id, "reject")}
                            >
                              <X className="h-3.5 w-3.5" /> {tx("拒绝", "Reject")}
                            </Button>
                          </div>
                        )}
                      </li>
                    ))}
                  </ul>
                )}

                <form className="grid gap-2 rounded-md border border-border p-2 sm:grid-cols-2" onSubmit={(e) => void handleCreateProposal(e)}>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-lp-kind`}>{tx("目标类型", "Target kind")}</label>
                    <select id={`${id}-lp-kind`} className={SELECT} value={lpKind} onChange={(e) => setLpKind(e.target.value as LearningTargetKind)}>
                      <option value="playbook">playbook</option>
                      <option value="knowledge_note">knowledge_note</option>
                      <option value="routing_rule">routing_rule</option>
                    </select>
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-lp-ref`}>{tx("目标引用（slug 或笔记路径）", "Target ref (slug or note path)")}</label>
                    <Input id={`${id}-lp-ref`} value={lpRef} onChange={(e) => setLpRef(e.target.value)} placeholder="incident-triage or notes/oncall.md" />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-lp-title`}>{tx("提案标题", "Proposal title")}</label>
                    <Input
                      id={`${id}-lp-title`}
                      value={lpTitle}
                      onChange={(e) => setLpTitle(e.target.value)}
                      placeholder={tx("补充超时排查步骤", "Add timeout check step")}
                    />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-lp-rationale`}>{tx("提案依据", "Rationale")}</label>
                    <Input
                      id={`${id}-lp-rationale`}
                      value={lpRationale}
                      onChange={(e) => setLpRationale(e.target.value)}
                      placeholder={tx("来自值班复盘的改进建议", "Operator feedback from incident review")}
                    />
                  </div>
                  <div className="sm:col-span-2">
                    <label className={LABEL} htmlFor={`${id}-lp-content`}>{tx("建议内容", "Proposed content")}</label>
                    <textarea
                      id={`${id}-lp-content`}
                      rows={3}
                      className="w-full rounded-md border border-input bg-transparent p-2 text-xs text-foreground"
                      value={lpProposed}
                      onChange={(e) => setLpProposed(e.target.value)}
                      placeholder={tx("输入建议修改后的 SOP Markdown 或笔记正文…", "Proposed SOP markdown or note content…")}
                    />
                  </div>
                  <div className="sm:col-span-2">
                    <Button type="submit" size="sm" disabled={busy || !lpRef.trim() || !lpTitle.trim() || !lpProposed.trim()}>
                      {tx("提交 Diff 提案", "Propose Diff")}
                    </Button>
                  </div>
                </form>
              </div>
            )}

            {tab === "collab" && (
              <div className="space-y-3">
                <div className="space-y-2 rounded-md border border-border p-2">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-1.5">
                      <Activity className="h-3.5 w-3.5 text-muted-foreground" />
                      <span className="text-xs font-medium">
                        {tx("工作账本静默心跳巡检", "Work-Ledger Quiet Heartbeat Patrol")}
                      </span>
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5">
                      <label className="text-xs text-muted-foreground" htmlFor={`${id}-hb-sla`}>
                        {tx("SLA（小时）", "SLA (h)")}
                      </label>
                      <Input
                        id={`${id}-hb-sla`}
                        type="number"
                        min={1}
                        max={720}
                        value={hbSlaHours}
                        onChange={(e) => setHbSlaHours(e.target.value)}
                        className="h-8 w-20 text-xs"
                      />
                      <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void handleRunHeartbeat()}>
                        {tx("运行心跳巡检", "Run Heartbeat")}
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        aria-label={tx("刷新协作与心跳", "Refresh collaboration and heartbeat")}
                        disabled={loading || busy}
                        onClick={() => void loadCollabAndHeartbeat()}
                      >
                        <RefreshCw className="h-3.5 w-3.5" />
                      </Button>
                    </div>
                  </div>
                  {lastHeartbeat && (
                    <div className="space-y-1">
                      <div className="flex flex-wrap items-center gap-1.5 text-xs">
                        <Badge variant={heartbeatOutcomeVariant(lastHeartbeat.outcome)}>{lastHeartbeat.outcome}</Badge>
                        <span className="text-muted-foreground">
                          {tx(
                            `已扫描 ${lastHeartbeat.scanned_count} · 超时 ${lastHeartbeat.escalated_count} · 通知：${String(lastHeartbeat.notify)}`,
                            `scanned ${lastHeartbeat.scanned_count} · overdue ${lastHeartbeat.escalated_count} · notify: ${String(lastHeartbeat.notify)}`,
                          )}
                        </span>
                      </div>
                      {lastHeartbeat.escalated.length > 0 && (
                        <ul className="space-y-1">
                          {lastHeartbeat.escalated.map((item) => (
                            <li key={item.item_id} className="flex flex-wrap items-center gap-1.5 text-xs">
                              <Badge variant="destructive">{item.severity}</Badge>
                              <code>{item.item_id}</code>
                              <span>{item.title}</span>
                              <span className="text-muted-foreground">({item.breach_reason})</span>
                            </li>
                          ))}
                        </ul>
                      )}
                    </div>
                  )}
                  {heartbeatRuns && heartbeatRuns.length > 0 && (
                    <ul className="space-y-1 border-t border-border pt-2">
                      {heartbeatRuns.slice(0, 5).map((run) => (
                        <li key={run.run_id} className="flex flex-wrap items-center justify-between gap-2 text-xs">
                          <div className="flex items-center gap-1.5">
                            <Badge variant={heartbeatOutcomeVariant(run.outcome)}>{run.outcome}</Badge>
                            <code className="text-[11px] text-muted-foreground">{run.run_id}</code>
                          </div>
                          <span className="text-muted-foreground">
                            {tx(`到期 ${run.due_count} · 升级 ${run.escalated_count}`, `due ${run.due_count} · escalated ${run.escalated_count}`)}
                          </span>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>

                <div className="space-y-2">
                  <p className="text-xs text-muted-foreground">
                    {tx(
                      "类型化跨 Bot 协作：question（跳数 ≤ 2）、handoff（worker 层级返回 403 拒绝）、status（仅记录不唤醒目标）。",
                      "Typed Inter-Bot Collaboration: question (hop ≤ 2), handoff (worker tier refused with 403), status (logged without target wakeup).",
                    )}
                  </p>
                  {!collabs || collabs.length === 0 ? (
                    <p className="text-xs text-muted-foreground">
                      {tx("该 Bot 暂无协作请求。", "No collaboration requests for this Bot yet.")}
                    </p>
                  ) : (
                    <ul className="space-y-2">
                      {collabs.map((req) => (
                        <li key={req.collab_id} className="space-y-1.5 rounded-md border border-border p-2">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <Badge variant="outline">{req.collab_kind}</Badge>
                            <Badge variant={collabStateVariant(req.state)}>{req.state}</Badge>
                            <Badge variant="outline">tier: {req.caller_tier}</Badge>
                            <Badge variant="outline">hop {req.hop_depth}</Badge>
                            <span className="text-sm font-medium">{req.subject}</span>
                          </div>
                          <p className="font-mono text-[11px] text-muted-foreground">
                            {req.from_manager_id} → {req.to_manager_id}
                            {req.effective_capabilities.length > 0
                              ? ` · caps: ${req.effective_capabilities.join(", ")}`
                              : ""}
                          </p>
                          {req.response_text && (
                            <p className="text-xs text-muted-foreground">
                              {tx("回复：", "Response: ")}
                              {req.response_text}
                            </p>
                          )}
                          {req.state === "open" && (
                            <div className="flex flex-wrap items-center gap-1.5">
                              <Input
                                aria-label={tx(`协作 ${req.collab_id} 的回复内容`, `Response for ${req.collab_id}`)}
                                value={collabReplies[req.collab_id] || ""}
                                onChange={(e) =>
                                  setCollabReplies((prev) => ({ ...prev, [req.collab_id]: e.target.value }))
                                }
                                placeholder={tx("回复说明…", "Response note…")}
                                className="h-8 min-w-[10rem] flex-1 text-xs"
                              />
                              <Button
                                type="button"
                                size="sm"
                                disabled={busy}
                                onClick={() =>
                                  void handleRespondCollab(
                                    req.collab_id,
                                    req.collab_kind === "handoff" ? "accepted" : "answered",
                                  )
                                }
                              >
                                {req.collab_kind === "handoff" ? tx("接受", "Accept") : tx("回复", "Answer")}
                              </Button>
                              <Button
                                type="button"
                                size="sm"
                                variant="outline"
                                disabled={busy}
                                onClick={() => void handleRespondCollab(req.collab_id, "rejected")}
                              >
                                {tx("拒绝", "Reject")}
                              </Button>
                            </div>
                          )}
                        </li>
                      ))}
                    </ul>
                  )}

                  <form className="grid gap-2 rounded-md border border-border p-2 sm:grid-cols-2" onSubmit={(e) => void handleSendCollab(e)}>
                    <div>
                      <label className={LABEL} htmlFor={`${id}-col-to`}>{tx("目标 Bot ID", "Target Bot ID")}</label>
                      <Input id={`${id}-col-to`} value={collabTo} onChange={(e) => setCollabTo(e.target.value)} placeholder="manager-release" />
                    </div>
                    <div>
                      <label className={LABEL} htmlFor={`${id}-col-kind`}>{tx("协作类型", "Kind")}</label>
                      <select id={`${id}-col-kind`} className={SELECT} value={collabKind} onChange={(e) => setCollabKind(e.target.value as CollabKind)}>
                        <option value="question">question</option>
                        <option value="handoff">handoff</option>
                        <option value="status">status</option>
                      </select>
                    </div>
                    <div>
                      <label className={LABEL} htmlFor={`${id}-col-tier`}>{tx("调用方层级", "Caller tier")}</label>
                      <select id={`${id}-col-tier`} className={SELECT} value={collabTier} onChange={(e) => setCollabTier(e.target.value as CallerTier)}>
                        <option value="operator">operator</option>
                        <option value="manager">manager</option>
                        <option value="planner">planner</option>
                        <option value="worker">worker</option>
                      </select>
                    </div>
                    <div>
                      <label className={LABEL} htmlFor={`${id}-col-subj`}>{tx("主题", "Subject")}</label>
                      <Input
                        id={`${id}-col-subj`}
                        value={collabSubject}
                        onChange={(e) => setCollabSubject(e.target.value)}
                        placeholder={tx("确认灰度发布状态", "Verify deployment readiness")}
                      />
                    </div>
                    <div className="sm:col-span-2">
                      <Button type="submit" size="sm" disabled={busy || !collabTo.trim() || !collabSubject.trim()}>
                        {tx("发起协作", "Send Collaboration")}
                      </Button>
                    </div>
                  </form>
                </div>
              </div>
            )}

            {tab === "vault" && (
              <div className="space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="text-xs text-muted-foreground">
                    {tx(
                      "宿主托管加密连接器凭据库。明文密钥与密文绝不返回给客户端或 Bot。",
                      "Host-managed encrypted connector credentials. Raw secrets and ciphertext are never returned to clients or Bots.",
                    )}
                  </p>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={loading || busy}
                    onClick={() => void loadCredentials()}
                  >
                    <RefreshCw className="h-3.5 w-3.5" /> {tx("刷新", "Refresh")}
                  </Button>
                </div>

                {!credentials || credentials.length === 0 ? (
                  <p className="text-xs text-muted-foreground">
                    {tx("尚未存储任何宿主连接器凭据。", "No host connector credentials stored yet.")}
                  </p>
                ) : (
                  <ul className="space-y-2">
                    {credentials.map((cred) => {
                      const auth = authResults[cred.credential_id];
                      return (
                        <li key={cred.credential_id} className="space-y-1 rounded-md border border-border p-2">
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <KeyRound className="h-3.5 w-3.5 text-muted-foreground" />
                              <span className="text-sm font-medium">{cred.display_name}</span>
                              <Badge variant="outline">{cred.connector_kind}</Badge>
                              <code className="text-xs text-muted-foreground">{cred.secret_hint}</code>
                              <Badge variant={policyVariant(cred.action_policy)}>{cred.action_policy}</Badge>
                            </div>
                            <div className="flex items-center gap-1">
                              <Button
                                type="button"
                                size="sm"
                                variant="outline"
                                disabled={busy}
                                onClick={() => void handleAuthorizeCredential(cred.credential_id)}
                              >
                                {tx("检查权限", "Check Access")}
                              </Button>
                              <Button
                                type="button"
                                size="sm"
                                variant="ghost"
                                disabled={busy}
                                aria-label={tx(`删除凭据 ${cred.display_name}`, `Delete credential ${cred.display_name}`)}
                                onClick={() => void handleDeleteCredential(cred.credential_id)}
                              >
                                <Trash2 className="h-3.5 w-3.5" />
                              </Button>
                            </div>
                          </div>
                          <p className="text-xs text-muted-foreground">
                            {tx("授权 Bot：", "Allowed Bots: ")}
                            {cred.allowed_managers.length > 0
                              ? cred.allowed_managers.join(", ")
                              : tx("无（默认拒绝）", "none (fail-closed)")}
                          </p>
                          {auth && (
                            <p className="text-xs text-muted-foreground">
                              {tx(`${auth.manager_id} 门禁结果：`, `Gate for ${auth.manager_id}: `)}
                              <strong>{auth.decision}</strong> — {auth.reason}
                            </p>
                          )}
                        </li>
                      );
                    })}
                  </ul>
                )}

                <form className="grid gap-2 rounded-md border border-border p-2 sm:grid-cols-2" onSubmit={(e) => void handleUpsertCredential(e)}>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-cv-kind`}>{tx("连接器类型", "Connector kind")}</label>
                    <Input id={`${id}-cv-kind`} value={credKind} onChange={(e) => setCredKind(e.target.value)} placeholder="github, webhook, slack" />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-cv-name`}>{tx("显示名称", "Display name")}</label>
                    <Input id={`${id}-cv-name`} value={credName} onChange={(e) => setCredName(e.target.value)} placeholder="GitHub Webhook Secret" />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-cv-secret`}>{tx("密钥（宿主端加密存储）", "Secret (encrypted on host)")}</label>
                    <Input id={`${id}-cv-secret`} type="password" value={credSecret} onChange={(e) => setCredSecret(e.target.value)} placeholder="whsec_…" />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-cv-policy`}>{tx("访问策略", "Action policy")}</label>
                    <select id={`${id}-cv-policy`} className={SELECT} value={credPolicy} onChange={(e) => setCredPolicy(e.target.value as ActionPolicy)}>
                      <option value="ask">ask</option>
                      <option value="allow">allow</option>
                      <option value="off">off</option>
                    </select>
                  </div>
                  <div className="sm:col-span-2">
                    <label className={LABEL} htmlFor={`${id}-cv-mgrs`}>{tx("授权 Bot（逗号分隔）", "Allowed Bots (comma-separated)")}</label>
                    <Input id={`${id}-cv-mgrs`} value={credManagers} onChange={(e) => setCredManagers(e.target.value)} placeholder="manager-ops, manager-dev" />
                  </div>
                  <div className="sm:col-span-2">
                    <Button type="submit" size="sm" disabled={busy || !credKind.trim() || !credName.trim() || !credSecret.trim()}>
                      {tx("保存凭据", "Store Credential")}
                    </Button>
                  </div>
                </form>
              </div>
            )}

            {tab === "warroom" && (
              <OncallWarRoomPanel
                managerId={managerId}
                onStatus={setNotice}
                onError={setError}
              />
            )}

            {tab === "brief" && (
              <MeetingBriefPanel
                managerId={managerId}
                onStatus={setNotice}
                onError={setError}
              />
            )}

            {tab === "blueprint" && (
              <PortableBlueprintPanel
                managerId={managerId}
                onStatus={setNotice}
                onError={setError}
                onApplied={() => {
                  void loadAll();
                  onDataMutated?.();
                }}
              />
            )}
          </CardContent>
        </Card>
      )}
    </div>
  );
}
