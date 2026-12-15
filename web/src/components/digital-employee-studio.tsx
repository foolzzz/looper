import { useCallback, useEffect, useId, useState } from "react";
import { ChevronDown, ChevronRight, Pause, Play, RotateCcw, Shield, Sparkles, Trash2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { LABEL, SELECT } from "@/components/registry-ui";
import {
  applyRoleTemplate,
  bindOwnedTrigger,
  deletePlaybook,
  listEntityWatches,
  listOwnedTriggers,
  listPlaybooks,
  listRoleTemplates,
  listTrustPolicies,
  matchPlaybooks,
  recordTrustOutcome,
  runScratchpadTidy,
  setTrustPolicy,
  transitionEntityWatch,
  unbindOwnedTrigger,
  undoScratchpadTidy,
  upsertEntityWatch,
  upsertPlaybook,
  type AutonomyLevel,
  type DigitalEmployeePlaybook,
  type EntityWatchRecord,
  type MatchedPlaybook,
  type OwnedTriggerBinding,
  type RoleTemplateRecord,
  type ScratchpadTidyResult,
  type StakesLevel,
  type TriggerKind,
  type TrustPolicyRecord,
  type WatchState,
} from "@/lib/api-digital-employees";
import { errorText } from "@/lib/use-action";

type StudioTab = "playbooks" | "triggers" | "watches" | "trust" | "templates" | "scratchpad";

const AUTONOMY_LEVELS: AutonomyLevel[] = ["L0_suggest", "L1_confirm", "L2_act_notify", "L3_silent"];
const STAKES_LEVELS: StakesLevel[] = ["low", "medium", "high", "critical"];

const AUTONOMY_LABEL: Record<AutonomyLevel, string> = {
  L0_suggest: "L0 Suggest",
  L1_confirm: "L1 Confirm (Gate)",
  L2_act_notify: "L2 Act & Notify",
  L3_silent: "L3 Silent",
};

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

/** Compact Studio panel for a Digital Employee's Playbooks, Owned Triggers,
 *  Entity Watches, L0-L3 Trust Matrix, Safe Role Templates, and Scratchpad Tidy-up.
 *  Collapsed by default so mounting inside Manager settings triggers zero network calls
 *  until explicitly opened. */
export function DigitalEmployeeStudio({
  managerId,
  managerName,
  defaultOpen = false,
}: {
  managerId: string;
  managerName: string;
  defaultOpen?: boolean;
}) {
  const id = useId();
  const [open, setOpen] = useState(defaultOpen);
  const [tab, setTab] = useState<StudioTab>("playbooks");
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

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    void loadAll(controller.signal);
    return () => controller.abort();
  }, [open, loadAll]);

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
      setNotice("Playbook saved.");
      await loadAll();
    });
  };

  const handleDeletePlaybook = async (playbookId: string) => {
    await runMutation(async () => {
      await deletePlaybook(playbookId);
      setNotice("Playbook removed.");
      await loadAll();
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
      setNotice("Trigger bound.");
      await loadAll();
    });
  };

  const handleUnbindTrigger = async (bindingId: string) => {
    await runMutation(async () => {
      await unbindOwnedTrigger(bindingId);
      setNotice("Trigger unbound.");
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
      setNotice("Entity watch saved.");
      await loadAll();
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
      setNotice("Watch paused for human takeover.");
      await loadAll();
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
      setNotice(resetBreaker ? "Circuit breaker reset and watch resumed." : "Watch resumed.");
      await loadAll();
    });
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
      setNotice("Trust policy saved.");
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
      setNotice(res.demoted ? `Auto-demoted ${actionClass} to ${res.new_autonomy}.` : res.reason);
      await loadAll();
    });
  };

  const handleApplyTemplate = async (templateId: string) => {
    await runMutation(async () => {
      const res = await applyRoleTemplate({ manager_id: managerId, template_id: templateId });
      setNotice(`Applied template "${res.template.name}" (${res.playbooks.length} playbooks, ${res.trust_policies.length} trust policies).`);
      await loadAll();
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
      setNotice(`Tidy-up complete: archived ${res.archived_count} entries (batch ${res.batch_id}).`);
    });
  };

  const handleUndoTidy = async () => {
    if (!lastTidy) return;
    await runMutation(async () => {
      const res = await undoScratchpadTidy({ batch_id: lastTidy.batch_id, manager_id: managerId });
      setLastTidy(null);
      setNotice(`Undid tidy batch ${res.batch_id}: restored ${res.restored_count} entries.`);
    });
  };

  const tabs: Array<{ key: StudioTab; label: string; count?: number }> = [
    { key: "playbooks", label: "Playbooks", count: playbooks.length },
    { key: "triggers", label: "Triggers", count: triggers.length },
    { key: "watches", label: "Watches", count: watches.length },
    { key: "trust", label: "Trust Matrix", count: policies.length },
    { key: "templates", label: "Role Templates", count: templates.length },
    { key: "scratchpad", label: "Scratchpad Tidy" },
  ];

  return (
    <div className="mt-3 border-t border-border pt-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <Button
          type="button"
          size="sm"
          variant="outline"
          aria-expanded={open}
          aria-controls={`${id}-studio`}
          onClick={() => setOpen((v) => !v)}
        >
          {open ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
          <Sparkles className="h-3.5 w-3.5" />
          Digital Employee Studio
        </Button>
        {open && (
          <span className="text-xs text-muted-foreground">
            {managerName} ({managerId})
          </span>
        )}
      </div>

      {open && (
        <Card id={`${id}-studio`} className="mt-2">
          <CardContent className="space-y-3 p-3">
            <div className="flex flex-wrap gap-1 border-b border-border pb-2" role="tablist" aria-label="Digital Employee Studio sections">
              {tabs.map((item) => (
                <Button
                  key={item.key}
                  type="button"
                  role="tab"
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

            {loading && <p role="status" className="text-xs text-muted-foreground">Loading studio state…</p>}
            {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
            {notice && <p role="status" className="text-xs text-muted-foreground">{notice}</p>}

            {tab === "playbooks" && (
              <div className="space-y-3">
                {playbooks.length === 0 ? (
                  <p className="text-xs text-muted-foreground">No on-demand Playbooks yet. Add one below or apply a Role Template.</p>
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
                            {!pb.enabled && <Badge variant="outline">disabled</Badge>}
                          </div>
                          {pb.trigger_keywords.length > 0 && (
                            <p className="text-xs text-muted-foreground">
                              Keywords: {pb.trigger_keywords.join(", ")}
                            </p>
                          )}
                        </div>
                        <Button
                          type="button"
                          size="sm"
                          variant="ghost"
                          disabled={busy}
                          aria-label={`Delete playbook ${pb.slug}`}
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
                    <label className={LABEL} htmlFor={`${id}-pb-slug`}>Slug</label>
                    <Input id={`${id}-pb-slug`} value={pbSlug} onChange={(e) => setPbSlug(e.target.value)} placeholder="incident-triage" />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-pb-title`}>Title</label>
                    <Input id={`${id}-pb-title`} value={pbTitle} onChange={(e) => setPbTitle(e.target.value)} placeholder="Incident Triage" />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-pb-kw`}>Trigger keywords (comma-separated)</label>
                    <Input id={`${id}-pb-kw`} value={pbKeywords} onChange={(e) => setPbKeywords(e.target.value)} placeholder="alert, 5xx, timeout" />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-pb-stakes`}>Stakes</label>
                    <select id={`${id}-pb-stakes`} className={SELECT} value={pbStakes} onChange={(e) => setPbStakes(e.target.value as StakesLevel)}>
                      {STAKES_LEVELS.map((s) => <option key={s} value={s}>{s}</option>)}
                    </select>
                  </div>
                  <div className="sm:col-span-2">
                    <label className={LABEL} htmlFor={`${id}-pb-sop`}>SOP Markdown</label>
                    <textarea
                      id={`${id}-pb-sop`}
                      rows={2}
                      className="w-full rounded-md border border-input bg-transparent p-2 text-xs text-foreground"
                      value={pbSop}
                      onChange={(e) => setPbSop(e.target.value)}
                      placeholder="1. Inspect error logs..."
                    />
                  </div>
                  <div className="sm:col-span-2">
                    <Button type="submit" size="sm" disabled={busy || !pbSlug.trim() || !pbTitle.trim()}>Save Playbook</Button>
                  </div>
                </form>

                <div className="space-y-2 rounded-md border border-border p-2">
                  <label className={LABEL} htmlFor={`${id}-pb-match`}>Test on-demand Playbook matcher</label>
                  <div className="flex gap-2">
                    <Input
                      id={`${id}-pb-match`}
                      value={matchQuery}
                      onChange={(e) => setMatchQuery(e.target.value)}
                      placeholder="Type a sample incoming alert or PR query…"
                    />
                    <Button type="button" size="sm" variant="outline" disabled={busy || !matchQuery.trim()} onClick={() => void handleTestMatch()}>
                      Match
                    </Button>
                  </div>
                  {matchResults !== null && (
                    <p className="text-xs text-muted-foreground">
                      {matchResults.length === 0
                        ? "No playbooks matched this query."
                        : `Matched ${matchResults.length}: ${matchResults.map((m) => `${m.playbook.slug} (score ${m.score})`).join(", ")}`}
                    </p>
                  )}
                </div>
              </div>
            )}

            {tab === "triggers" && (
              <div className="space-y-3">
                {triggers.length === 0 ? (
                  <p className="text-xs text-muted-foreground">No schedules or webhooks bound to this Digital Employee.</p>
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
                          Unbind
                        </Button>
                      </li>
                    ))}
                  </ul>
                )}

                <form className="flex flex-wrap items-end gap-2 rounded-md border border-border p-2" onSubmit={(e) => void handleBindTrigger(e)}>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-trg-kind`}>Kind</label>
                    <select id={`${id}-trg-kind`} className={SELECT} value={triggerKind} onChange={(e) => setTriggerKind(e.target.value as TriggerKind)}>
                      <option value="schedule">schedule</option>
                      <option value="webhook">webhook</option>
                    </select>
                  </div>
                  <div className="min-w-[12rem] flex-1">
                    <label className={LABEL} htmlFor={`${id}-trg-id`}>Trigger ID</label>
                    <Input id={`${id}-trg-id`} value={triggerId} onChange={(e) => setTriggerId(e.target.value)} placeholder="sched-nightly or wh-github-pr" />
                  </div>
                  <Button type="submit" size="sm" disabled={busy || !triggerId.trim()}>Bind Trigger</Button>
                </form>
              </div>
            )}

            {tab === "watches" && (
              <div className="space-y-3">
                {watches.length === 0 ? (
                  <p className="text-xs text-muted-foreground">No active Entity Watches.</p>
                ) : (
                  <ul className="space-y-2">
                    {watches.map((w) => (
                      <li key={w.watch_id} className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border p-2">
                        <div className="space-y-1">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <Badge variant="outline">{w.entity_kind}</Badge>
                            <span className="text-sm font-medium">{w.entity_ref}</span>
                            <Badge variant={watchStateVariant(w.state)}>{w.state}</Badge>
                            <Badge variant="outline">attempts {w.attempt_count}/{w.max_attempts}</Badge>
                            {w.human_takeover && <Badge variant="warning">human takeover</Badge>}
                            {w.state === "circuit_broken" && <Badge variant="destructive">3-strike breaker</Badge>}
                          </div>
                          {w.last_fingerprint && (
                            <p className="font-mono text-xs text-muted-foreground">
                              fingerprint: {w.last_fingerprint}
                            </p>
                          )}
                        </div>
                        <div className="flex flex-wrap gap-1">
                          {w.state !== "human_takeover_paused" && w.state !== "resolved" && (
                            <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void handlePauseWatch(w.watch_id)}>
                              <Pause className="h-3.5 w-3.5" /> Pause
                            </Button>
                          )}
                          {w.state === "human_takeover_paused" && (
                            <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void handleResumeWatch(w.watch_id, false)}>
                              <Play className="h-3.5 w-3.5" /> Resume
                            </Button>
                          )}
                          {w.state === "circuit_broken" && (
                            <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void handleResumeWatch(w.watch_id, true)}>
                              <RotateCcw className="h-3.5 w-3.5" /> Reset breaker
                            </Button>
                          )}
                        </div>
                      </li>
                    ))}
                  </ul>
                )}

                <form className="grid gap-2 rounded-md border border-border p-2 sm:grid-cols-2" onSubmit={(e) => void handleCreateWatch(e)}>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-w-kind`}>Entity kind</label>
                    <Input id={`${id}-w-kind`} value={watchKind} onChange={(e) => setWatchKind(e.target.value)} placeholder="pull_request" />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-w-ref`}>Entity ref</label>
                    <Input id={`${id}-w-ref`} value={watchRef} onChange={(e) => setWatchRef(e.target.value)} placeholder="org/repo#42" />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-w-fp`}>Fingerprint (SHA / digest)</label>
                    <Input id={`${id}-w-fp`} value={watchFp} onChange={(e) => setWatchFp(e.target.value)} placeholder="abc1234" />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-w-bots`}>Bot allowlist (comma-separated)</label>
                    <Input id={`${id}-w-bots`} value={watchBots} onChange={(e) => setWatchBots(e.target.value)} placeholder="github-actions[bot]" />
                  </div>
                  <div className="sm:col-span-2">
                    <Button type="submit" size="sm" disabled={busy || !watchKind.trim() || !watchRef.trim()}>Add Watch</Button>
                  </div>
                </form>
              </div>
            )}

            {tab === "trust" && (
              <div className="space-y-3">
                <p className="text-xs text-muted-foreground">
                  High and critical stakes always require L1 Gate confirmation regardless of trust promotion.
                </p>
                {policies.length === 0 ? (
                  <p className="text-xs text-muted-foreground">No trust policies configured yet.</p>
                ) : (
                  <ul className="space-y-2">
                    {policies.map((pol) => (
                      <li key={pol.policy_id} className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border p-2">
                        <div className="space-y-1">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <code className="text-xs font-medium">{pol.action_class}</code>
                            <Badge variant={stakesVariant(pol.stakes_level)}>{pol.stakes_level}</Badge>
                            <Badge variant="outline">effective: {pol.decision.effective_autonomy}</Badge>
                            {pol.decision.clamped_by_stakes && (
                              <Badge variant="warning">clamped to L1 Gate</Badge>
                            )}
                          </div>
                          <p className="text-xs text-muted-foreground">
                            +{pol.consecutive_successes} ok · -{pol.consecutive_rejections}/{pol.auto_demote_threshold} auto-demote
                          </p>
                        </div>
                        <div className="flex flex-wrap items-center gap-1.5">
                          <select
                            aria-label={`Autonomy level for ${pol.action_class}`}
                            className={SELECT}
                            value={pol.autonomy_level}
                            disabled={busy}
                            onChange={(e) => void handleUpdateAutonomy(pol, e.target.value as AutonomyLevel)}
                          >
                            {AUTONOMY_LEVELS.map((lvl) => (
                              <option key={lvl} value={lvl}>{AUTONOMY_LABEL[lvl]}</option>
                            ))}
                          </select>
                          <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => void handleOutcome(pol.action_class, "approved")}>
                            +OK
                          </Button>
                          <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => void handleOutcome(pol.action_class, "rejected")}>
                            -Reject
                          </Button>
                        </div>
                      </li>
                    ))}
                  </ul>
                )}

                <form className="flex flex-wrap items-end gap-2 rounded-md border border-border p-2" onSubmit={(e) => void handleAddTrustPolicy(e)}>
                  <div className="min-w-[10rem] flex-1">
                    <label className={LABEL} htmlFor={`${id}-tp-class`}>Action class</label>
                    <Input id={`${id}-tp-class`} value={trustActionClass} onChange={(e) => setTrustActionClass(e.target.value)} placeholder="code_fix_push" />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-tp-stakes`}>Stakes</label>
                    <select id={`${id}-tp-stakes`} className={SELECT} value={trustStakes} onChange={(e) => setTrustStakes(e.target.value as StakesLevel)}>
                      {STAKES_LEVELS.map((s) => <option key={s} value={s}>{s}</option>)}
                    </select>
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-tp-lvl`}>Autonomy</label>
                    <select id={`${id}-tp-lvl`} className={SELECT} value={trustAutonomy} onChange={(e) => setTrustAutonomy(e.target.value as AutonomyLevel)}>
                      {AUTONOMY_LEVELS.map((lvl) => <option key={lvl} value={lvl}>{AUTONOMY_LABEL[lvl]}</option>)}
                    </select>
                  </div>
                  <Button type="submit" size="sm" disabled={busy || !trustActionClass.trim()}>Set Policy</Button>
                </form>
              </div>
            )}

            {tab === "templates" && (
              <div className="space-y-2">
                {templates.map((tpl) => (
                  <div key={tpl.template_id} className="flex flex-wrap items-start justify-between gap-2 rounded-md border border-border p-2">
                    <div className="min-w-0 flex-1 space-y-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <Shield className="h-3.5 w-3.5 text-muted-foreground" />
                        <span className="text-sm font-medium">{tpl.name}</span>
                        <code className="text-xs text-muted-foreground">{tpl.template_id}</code>
                        {tpl.read_only && <Badge variant="outline">read-only</Badge>}
                      </div>
                      <p className="text-xs text-muted-foreground">{tpl.summary}</p>
                      <p className="text-xs text-muted-foreground">
                        Includes {tpl.playbooks.length} playbooks &amp; {tpl.trust_policies.length} trust policies.
                      </p>
                    </div>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={busy}
                      onClick={() => void handleApplyTemplate(tpl.template_id)}
                    >
                      Apply template
                    </Button>
                  </div>
                ))}
              </div>
            )}

            {tab === "scratchpad" && (
              <div className="space-y-3">
                <p className="text-xs text-muted-foreground">
                  Bounded zero-tool Tidy-up archives duplicate, stale, or excess unpinned entries strictly inside this
                  employee&apos;s ephemeral working scratchpad. Authoritative vault notes and Playbooks are never touched.
                </p>
                <div className="flex flex-wrap items-end gap-2">
                  <div>
                    <label className={LABEL} htmlFor={`${id}-sp-max`}>Max active</label>
                    <Input id={`${id}-sp-max`} type="number" min={0} max={500} value={maxActive} onChange={(e) => setMaxActive(e.target.value)} className="w-24" />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor={`${id}-sp-days`}>Stale days</label>
                    <Input id={`${id}-sp-days`} type="number" min={0} max={365} value={staleDays} onChange={(e) => setStaleDays(e.target.value)} className="w-24" />
                  </div>
                  <Button type="button" size="sm" disabled={busy} onClick={() => void handleRunTidy()}>
                    Run Tidy-up
                  </Button>
                  {lastTidy && (
                    <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void handleUndoTidy()}>
                      <RotateCcw className="h-3.5 w-3.5" /> Undo last tidy
                    </Button>
                  )}
                </div>
                {lastTidy && (
                  <p className="font-mono text-xs text-muted-foreground">
                    Batch {lastTidy.batch_id}: archived {lastTidy.archived_count} ({lastTidy.total_active_before} → {lastTidy.total_active_after} active)
                  </p>
                )}
              </div>
            )}
          </CardContent>
        </Card>
      )}
    </div>
  );
}
