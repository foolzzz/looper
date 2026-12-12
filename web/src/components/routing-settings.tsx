import { useEffect, useId, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  GitBranch,
  Loader2,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  Trash2,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { LABEL, SELECT } from "@/components/registry-ui";
import { fetchChannelConfigs, fetchManagers, type ChannelConfig, type ManagerInfo } from "@/lib/api";
import {
  createRoutingRule,
  deleteRoutingRule,
  fetchRoutingMetrics,
  fetchRoutingRules,
  simulateRouting,
  updateRoutingRule,
  type RoutingMetrics,
  type RoutingRule,
  type RoutingRuleAction,
  type RoutingSimulateResult,
  type RuleChannelType,
  type RuleChatKind,
  type RuleSenderKind,
  type RuleTriggerKind,
} from "@/lib/routing-rules-api";

interface RuleDraft {
  name: string;
  priority: string;
  enabled: boolean;
  action: RoutingRuleAction;
  target_manager_id: string;
  pool_manager_ids: string[];
  channel_id: string;
  channel_type: string;
  chat_id: string;
  chat_kind: string;
  trigger_kind: string;
  sender_kind: string;
  text_regex: string;
}

function emptyDraft(defaultManagerId = "manager"): RuleDraft {
  return {
    name: "",
    priority: "100",
    enabled: true,
    action: "route_to",
    target_manager_id: defaultManagerId,
    pool_manager_ids: [],
    channel_id: "",
    channel_type: "",
    chat_id: "",
    chat_kind: "",
    trigger_kind: "",
    sender_kind: "",
    text_regex: "",
  };
}

function draftFromRule(rule: RoutingRule): RuleDraft {
  return {
    name: rule.name,
    priority: String(rule.priority),
    enabled: rule.enabled,
    action: rule.action,
    target_manager_id: rule.target_manager_id ?? "manager",
    pool_manager_ids: [...rule.pool_manager_ids],
    channel_id: rule.channel_id ?? "",
    channel_type: rule.channel_type ?? "",
    chat_id: rule.chat_id ?? "",
    chat_kind: rule.chat_kind ?? "",
    trigger_kind: rule.trigger_kind ?? "",
    sender_kind: rule.sender_kind ?? "",
    text_regex: rule.text_regex ?? "",
  };
}

function formatPct(value: number | null): string {
  if (value === null || Number.isNaN(value)) return "–";
  return `${(value * 100).toFixed(1)}%`;
}

function formatMs(value: number | null): string {
  if (value === null || Number.isNaN(value)) return "–";
  return `${value.toFixed(0)} ms`;
}

function RoutingMetricsCard({ managerNames }: { managerNames: Map<string, string> }) {
  const id = useId();
  const [days, setDays] = useState(7);
  const [metrics, setMetrics] = useState<RoutingMetrics | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const load = async (windowDays = days) => {
    setLoading(true);
    setError("");
    try {
      const data = await fetchRoutingMetrics(windowDays);
      setMetrics(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load routing metrics.");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void load(days);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [days]);

  const layerEntries = metrics ? Object.entries(metrics.by_layer) : [];
  const managerEntries = metrics ? Object.entries(metrics.by_manager) : [];

  return (
    <Card>
      <CardHeader className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <CardTitle className="text-base text-foreground">Routing metrics</CardTitle>
          <p className="text-xs text-muted-foreground">
            Real inbound global-router decisions over the selected window. Dry-run simulations are excluded.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <label htmlFor={`${id}-days`} className="sr-only">Window</label>
          <select
            id={`${id}-days`}
            value={days}
            onChange={(e) => setDays(Number(e.target.value))}
            className="rounded-md border border-input bg-background px-2.5 py-1.5 text-xs text-foreground outline-none focus:ring-2 focus:ring-ring"
          >
            <option value={1}>Last 24h</option>
            <option value={7}>Last 7d</option>
            <option value={30}>Last 30d</option>
          </select>
          <Button type="button" variant="outline" size="sm" disabled={loading} onClick={() => void load(days)}>
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin motion-reduce:animate-none" : ""}`} aria-hidden="true" />
            Refresh
          </Button>
        </div>
      </CardHeader>
      <CardContent className="space-y-4">
        {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
        {metrics?.r4_alert && (
          <div role="alert" className="flex items-start gap-2 rounded-md border border-warning/50 bg-warning/10 px-3 py-2 text-xs text-foreground">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-warning" aria-hidden="true" />
            <span>
              R4 LLM router error rate is elevated ({formatPct(metrics.r4_error_rate)} across {metrics.r4_calls} calls).
              Check the <code className="font-mono">chat_router</code> model configuration and runtime health.
            </span>
          </div>
        )}
        {loading && !metrics ? (
          <p role="status" className="text-xs text-muted-foreground">Loading routing metrics…</p>
        ) : metrics ? (
          <>
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
              <div className="rounded-md border border-border px-3 py-2">
                <p className="text-[11px] text-muted-foreground">Total decisions</p>
                <p className="mt-0.5 text-lg font-semibold tabular-nums">{metrics.total}</p>
                <p className="text-[11px] text-muted-foreground tabular-nums">
                  {metrics.routed} routed · {metrics.ignored} ignored
                </p>
              </div>
              <div className="rounded-md border border-border px-3 py-2">
                <p className="text-[11px] text-muted-foreground">Ignore / Fallback</p>
                <p className="mt-0.5 text-lg font-semibold tabular-nums">
                  {formatPct(metrics.ignore_rate)} / {formatPct(metrics.fallback_rate)}
                </p>
                <p className="text-[11px] text-muted-foreground tabular-nums">
                  Rate limited: {metrics.rate_limited_count}
                </p>
              </div>
              <div className="rounded-md border border-border px-3 py-2">
                <p className="text-[11px] text-muted-foreground">R4 LLM latency</p>
                <p className="mt-0.5 text-lg font-semibold tabular-nums">
                  P50 {formatMs(metrics.r4_latency_p50_ms)}
                </p>
                <p className="text-[11px] text-muted-foreground tabular-nums">
                  P95 {formatMs(metrics.r4_latency_p95_ms)} · {metrics.r4_calls} calls
                </p>
              </div>
              <div className="rounded-md border border-border px-3 py-2">
                <p className="text-[11px] text-muted-foreground">R0 pruned / R4 errors</p>
                <p className="mt-0.5 text-lg font-semibold tabular-nums">
                  {metrics.r0_pruned_total} / {metrics.r4_error_count}
                </p>
                <p className="text-[11px] text-muted-foreground tabular-nums">
                  R4 error rate: {formatPct(metrics.r4_error_rate)}
                </p>
              </div>
            </div>
            {(layerEntries.length > 0 || managerEntries.length > 0) && (
              <div className="grid gap-3 border-t border-border pt-3 sm:grid-cols-2">
                <div className="space-y-1.5">
                  <p className="text-xs font-medium text-muted-foreground">By route layer</p>
                  <div className="flex flex-wrap gap-1.5">
                    {layerEntries.length === 0 ? (
                      <span className="text-xs text-muted-foreground">None</span>
                    ) : (
                      layerEntries.map(([layer, count]) => (
                        <Badge key={layer} variant="outline" className="font-mono text-[11px]">
                          {layer}: {count}
                        </Badge>
                      ))
                    )}
                  </div>
                </div>
                <div className="space-y-1.5">
                  <p className="text-xs font-medium text-muted-foreground">By Manager</p>
                  <div className="flex flex-wrap gap-1.5">
                    {managerEntries.length === 0 ? (
                      <span className="text-xs text-muted-foreground">None</span>
                    ) : (
                      managerEntries.map(([mid, count]) => (
                        <Badge key={mid} variant="outline" className="text-[11px]">
                          {managerNames.get(mid) ?? mid}: {count}
                        </Badge>
                      ))
                    )}
                  </div>
                </div>
              </div>
            )}
          </>
        ) : null}
      </CardContent>
    </Card>
  );
}

function RoutingRulesCard({
  channels,
  managers,
  managerNames,
}: {
  channels: ChannelConfig[];
  managers: ManagerInfo[];
  managerNames: Map<string, string>;
}) {
  const id = useId();
  const [rules, setRules] = useState<RoutingRule[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [formOpen, setFormOpen] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [draft, setDraft] = useState<RuleDraft>(() => emptyDraft());
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState("");

  const load = async () => {
    setLoading(true);
    setError("");
    try {
      setRules(await fetchRoutingRules());
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load routing rules.");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void load();
  }, []);

  const openCreate = () => {
    setEditingId(null);
    setDraft(emptyDraft(managers[0]?.id ?? "manager"));
    setFormError("");
    setFormOpen(true);
  };

  const openEdit = (rule: RoutingRule) => {
    setEditingId(rule.id);
    setDraft(draftFromRule(rule));
    setFormError("");
    setFormOpen(true);
  };

  const togglePoolManager = (managerId: string) => {
    setDraft((prev) => ({
      ...prev,
      pool_manager_ids: prev.pool_manager_ids.includes(managerId)
        ? prev.pool_manager_ids.filter((m) => m !== managerId)
        : [...prev.pool_manager_ids, managerId],
    }));
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setFormError("");
    const priorityNum = Number.parseInt(draft.priority, 10);
    if (!draft.name.trim()) {
      setFormError("Rule name is required.");
      return;
    }
    if (Number.isNaN(priorityNum) || priorityNum < 0 || priorityNum > 10000) {
      setFormError("Priority must be an integer between 0 and 10000.");
      return;
    }
    if (draft.action === "route_to" && !draft.target_manager_id) {
      setFormError("Choose a target Manager for route_to.");
      return;
    }
    if (draft.action === "narrow_pool" && draft.pool_manager_ids.length === 0) {
      setFormError("Select at least one Manager for narrow_pool.");
      return;
    }

    const payload = {
      name: draft.name.trim(),
      priority: priorityNum,
      enabled: draft.enabled,
      action: draft.action,
      target_manager_id: draft.action === "route_to" ? draft.target_manager_id : null,
      pool_manager_ids: draft.action === "narrow_pool" ? draft.pool_manager_ids : [],
      channel_id: draft.channel_id || null,
      channel_type: (draft.channel_type || null) as RuleChannelType | null,
      chat_id: draft.chat_id.trim() || null,
      chat_kind: (draft.chat_kind || null) as RuleChatKind | null,
      trigger_kind: (draft.trigger_kind || null) as RuleTriggerKind | null,
      sender_kind: (draft.sender_kind || null) as RuleSenderKind | null,
      text_regex: draft.text_regex || null,
    };

    setSaving(true);
    try {
      if (editingId) {
        await updateRoutingRule(editingId, payload);
      } else {
        await createRoutingRule(payload);
      }
      setFormOpen(false);
      setEditingId(null);
      await load();
    } catch (err) {
      setFormError(err instanceof Error ? err.message : "Failed to save routing rule.");
    } finally {
      setSaving(false);
    }
  };

  const handleToggleEnabled = async (rule: RoutingRule, nextEnabled: boolean) => {
    setError("");
    try {
      await updateRoutingRule(rule.id, { enabled: nextEnabled });
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to toggle rule.");
    }
  };

  const handleDelete = async (rule: RoutingRule) => {
    setError("");
    try {
      await deleteRoutingRule(rule.id);
      if (editingId === rule.id) {
        setFormOpen(false);
        setEditingId(null);
      }
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete rule.");
    }
  };

  const conditionBadges = (rule: RoutingRule): string[] => {
    const items: string[] = [];
    if (rule.channel_id) items.push(`channel=${rule.channel_id}`);
    if (rule.channel_type) items.push(`type=${rule.channel_type}`);
    if (rule.chat_id) items.push(`chat=${rule.chat_id}`);
    if (rule.chat_kind) items.push(`kind=${rule.chat_kind}`);
    if (rule.trigger_kind) items.push(`trigger=${rule.trigger_kind}`);
    if (rule.sender_kind) items.push(`sender=${rule.sender_kind}`);
    if (rule.text_regex) items.push(`regex=/${rule.text_regex}/`);
    return items;
  };

  return (
    <Card>
      <CardHeader className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <CardTitle className="flex items-center gap-2 text-base text-foreground">
            <GitBranch className="h-4 w-4 text-primary" aria-hidden="true" />
            Routing rules (R2)
          </CardTitle>
          <p className="text-xs text-muted-foreground">
            Evaluated in priority order (lowest number first) after explicit #alias tags and before thread affinity /
            R4 LLM routing. Rules never bypass R0 security pruning.
          </p>
        </div>
        <Button type="button" size="sm" onClick={openCreate}>
          <Plus className="h-3.5 w-3.5" aria-hidden="true" />
          New rule
        </Button>
      </CardHeader>
      <CardContent className="space-y-4">
        {error && <p role="alert" className="text-xs text-destructive">{error}</p>}

        {formOpen && (
          <form onSubmit={handleSubmit} className="space-y-4 rounded-md border border-primary/40 bg-muted/20 p-4">
            <div className="flex items-center justify-between gap-2">
              <h3 className="text-sm font-semibold">{editingId ? "Edit routing rule" : "Create routing rule"}</h3>
              <Button type="button" variant="ghost" size="sm" onClick={() => setFormOpen(false)} aria-label="Close rule form">
                <X className="h-4 w-4" />
              </Button>
            </div>
            <div className="grid gap-3 sm:grid-cols-3">
              <div className="space-y-1 sm:col-span-2">
                <label htmlFor={`${id}-name`} className={LABEL}>Name</label>
                <Input
                  id={`${id}-name`}
                  value={draft.name}
                  onChange={(e) => setDraft({ ...draft, name: e.target.value })}
                  placeholder="Route P0 alerts to Ops"
                  maxLength={120}
                />
              </div>
              <div className="space-y-1">
                <label htmlFor={`${id}-priority`} className={LABEL}>Priority (0–10000)</label>
                <Input
                  id={`${id}-priority`}
                  type="number"
                  min={0}
                  max={10000}
                  value={draft.priority}
                  onChange={(e) => setDraft({ ...draft, priority: e.target.value })}
                />
              </div>
            </div>

            <div className="grid gap-3 sm:grid-cols-2">
              <div className="space-y-1">
                <label htmlFor={`${id}-action`} className={LABEL}>Action</label>
                <select
                  id={`${id}-action`}
                  className={SELECT}
                  value={draft.action}
                  onChange={(e) => setDraft({ ...draft, action: e.target.value as RoutingRuleAction })}
                >
                  <option value="route_to">Route directly to Manager</option>
                  <option value="narrow_pool">Narrow candidate pool</option>
                  <option value="ignore">Ignore silently</option>
                </select>
              </div>
              {draft.action === "route_to" && (
                <div className="space-y-1">
                  <label htmlFor={`${id}-target`} className={LABEL}>Target Manager</label>
                  <select
                    id={`${id}-target`}
                    className={SELECT}
                    value={draft.target_manager_id}
                    onChange={(e) => setDraft({ ...draft, target_manager_id: e.target.value })}
                  >
                    {managers.map((m) => (
                      <option key={m.id} value={m.id}>
                        {m.name} ({m.id})
                      </option>
                    ))}
                  </select>
                </div>
              )}
            </div>

            {draft.action === "narrow_pool" && (
              <div className="space-y-1.5">
                <span className={LABEL}>Candidate pool Managers</span>
                <div className="flex flex-wrap gap-2">
                  {managers.map((m) => {
                    const checked = draft.pool_manager_ids.includes(m.id);
                    return (
                      <label
                        key={m.id}
                        className="flex cursor-pointer items-center gap-1.5 rounded-md border border-border px-2.5 py-1.5 text-xs"
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() => togglePoolManager(m.id)}
                        />
                        <span>{m.name}</span>
                      </label>
                    );
                  })}
                </div>
              </div>
            )}

            <div className="grid gap-3 border-t border-border pt-3 sm:grid-cols-3">
              <div className="space-y-1">
                <label htmlFor={`${id}-channel`} className={LABEL}>Channel (optional)</label>
                <select
                  id={`${id}-channel`}
                  className={SELECT}
                  value={draft.channel_id}
                  onChange={(e) => setDraft({ ...draft, channel_id: e.target.value })}
                >
                  <option value="">Any channel</option>
                  {channels.map((c) => (
                    <option key={c.channel_id} value={c.channel_id}>
                      {c.display_name} ({c.channel_id})
                    </option>
                  ))}
                </select>
              </div>
              <div className="space-y-1">
                <label htmlFor={`${id}-channel-type`} className={LABEL}>Channel type (optional)</label>
                <select
                  id={`${id}-channel-type`}
                  className={SELECT}
                  value={draft.channel_type}
                  onChange={(e) => setDraft({ ...draft, channel_type: e.target.value })}
                >
                  <option value="">Any type</option>
                  <option value="lark">lark</option>
                  <option value="lark_bot">lark_bot</option>
                  <option value="telegram">telegram</option>
                </select>
              </div>
              <div className="space-y-1">
                <label htmlFor={`${id}-chat-id`} className={LABEL}>Chat ID (optional)</label>
                <Input
                  id={`${id}-chat-id`}
                  value={draft.chat_id}
                  onChange={(e) => setDraft({ ...draft, chat_id: e.target.value })}
                  placeholder="oc_… or -100…"
                  className="font-mono"
                />
              </div>
              <div className="space-y-1">
                <label htmlFor={`${id}-chat-kind`} className={LABEL}>Chat kind (optional)</label>
                <select
                  id={`${id}-chat-kind`}
                  className={SELECT}
                  value={draft.chat_kind}
                  onChange={(e) => setDraft({ ...draft, chat_kind: e.target.value })}
                >
                  <option value="">Any</option>
                  <option value="group">Group</option>
                  <option value="direct">Direct</option>
                </select>
              </div>
              <div className="space-y-1">
                <label htmlFor={`${id}-trigger-kind`} className={LABEL}>Trigger kind (optional)</label>
                <select
                  id={`${id}-trigger-kind`}
                  className={SELECT}
                  value={draft.trigger_kind}
                  onChange={(e) => setDraft({ ...draft, trigger_kind: e.target.value })}
                >
                  <option value="">Any</option>
                  <option value="mention">Mention (@bot)</option>
                  <option value="ambient">Ambient (unmentioned)</option>
                  <option value="direct">Direct</option>
                </select>
              </div>
              <div className="space-y-1">
                <label htmlFor={`${id}-sender-kind`} className={LABEL}>Sender kind (optional)</label>
                <select
                  id={`${id}-sender-kind`}
                  className={SELECT}
                  value={draft.sender_kind}
                  onChange={(e) => setDraft({ ...draft, sender_kind: e.target.value })}
                >
                  <option value="">Any</option>
                  <option value="operator">Operator</option>
                  <option value="person">Person</option>
                  <option value="bot">Bot</option>
                </select>
              </div>
            </div>

            <div className="space-y-1">
              <label htmlFor={`${id}-regex`} className={LABEL}>Text regex (optional, max 256 chars, ReDoS-checked)</label>
              <Input
                id={`${id}-regex`}
                value={draft.text_regex}
                onChange={(e) => setDraft({ ...draft, text_regex: e.target.value })}
                placeholder="(?i)\b(P0|SEV1|outage)\b"
                maxLength={256}
                className="font-mono"
              />
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
              <div className="flex items-center gap-2">
                <Switch
                  checked={draft.enabled}
                  onChange={(checked) => setDraft({ ...draft, enabled: checked })}
                  label="Rule enabled"
                />
                <span className="text-xs text-muted-foreground">{draft.enabled ? "Enabled" : "Disabled"}</span>
              </div>
              <div className="flex items-center gap-2">
                {formError && <p role="alert" className="text-xs text-destructive">{formError}</p>}
                <Button type="button" variant="outline" size="sm" onClick={() => setFormOpen(false)}>
                  Cancel
                </Button>
                <Button type="submit" size="sm" disabled={saving}>
                  {saving && <Loader2 className="h-3.5 w-3.5 animate-spin motion-reduce:animate-none" aria-hidden="true" />}
                  {editingId ? "Save rule" : "Create rule"}
                </Button>
              </div>
            </div>
          </form>
        )}

        {loading ? (
          <p role="status" className="text-xs text-muted-foreground">Loading routing rules…</p>
        ) : rules.length === 0 ? (
          <p className="text-xs text-muted-foreground">
            No routing rules configured yet. Add a rule to deterministically route, narrow candidates, or silence matching messages before R4 LLM routing.
          </p>
        ) : (
          <ul className="divide-y divide-border rounded-md border border-border">
            {rules.map((rule) => {
              const conds = conditionBadges(rule);
              return (
                <li
                  key={rule.id}
                  className={`flex flex-col gap-2 px-3 py-3 text-xs sm:flex-row sm:items-center sm:justify-between ${rule.enabled ? "" : "opacity-60"}`}
                >
                  <div className="min-w-0 space-y-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <Badge variant="outline" className="font-mono text-[11px] tabular-nums">
                        P{rule.priority}
                      </Badge>
                      <span className="font-medium text-foreground">{rule.name}</span>
                      <Badge
                        variant={
                          rule.action === "ignore"
                            ? "warning"
                            : rule.action === "route_to"
                              ? "success"
                              : "default"
                        }
                      >
                        {rule.action === "route_to" &&
                          `route → ${managerNames.get(rule.target_manager_id ?? "") ?? rule.target_manager_id}`}
                        {rule.action === "narrow_pool" &&
                          `pool: ${rule.pool_manager_ids.map((mid) => managerNames.get(mid) ?? mid).join(", ")}`}
                        {rule.action === "ignore" && "ignore"}
                      </Badge>
                    </div>
                    <div className="flex flex-wrap gap-1.5 text-[11px] text-muted-foreground">
                      {conds.length === 0 ? (
                        <span>Matches any admitted message</span>
                      ) : (
                        conds.map((c) => (
                          <code key={c} className="rounded bg-muted px-1.5 py-0.5 font-mono text-[11px]">
                            {c}
                          </code>
                        ))
                      )}
                    </div>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    <Switch
                      checked={rule.enabled}
                      onChange={(checked) => void handleToggleEnabled(rule, checked)}
                      label={`Enable rule ${rule.name}`}
                    />
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      aria-label={`Edit rule ${rule.name}`}
                      onClick={() => openEdit(rule)}
                    >
                      <Pencil className="h-3.5 w-3.5" />
                    </Button>
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      aria-label={`Delete rule ${rule.name}`}
                      onClick={() => void handleDelete(rule)}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </Button>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}

function RoutingSimulatorCard({
  channels,
  managerNames,
}: {
  channels: ChannelConfig[];
  managerNames: Map<string, string>;
}) {
  const id = useId();
  const [channelId, setChannelId] = useState("");
  const [chatId, setChatId] = useState("oc_demo123456");
  const [chatKind, setChatKind] = useState<RuleChatKind>("group");
  const [triggerKind, setTriggerKind] = useState<RuleTriggerKind>("mention");
  const [senderId, setSenderId] = useState("");
  const [isOperator, setIsOperator] = useState(false);
  const [useLlm, setUseLlm] = useState(false);
  const [text, setText] = useState("");
  const [running, setRunning] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<RoutingSimulateResult | null>(null);

  useEffect(() => {
    if (!channelId && channels.length > 0) {
      const preferred = channels.find((c) => c.routing_mode === "global_router") ?? channels[0];
      setChannelId(preferred.channel_id);
      if (preferred.channel_type === "telegram" && chatId.startsWith("oc_")) {
        setChatId("-100123456");
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [channels]);

  const handleChannelChange = (nextChannelId: string) => {
    setChannelId(nextChannelId);
    const chosen = channels.find((c) => c.channel_id === nextChannelId);
    if (chosen?.channel_type === "telegram" && chatId.startsWith("oc_")) {
      setChatId("-100123456");
    } else if (chosen && chosen.channel_type !== "telegram" && !chatId.startsWith("oc_")) {
      setChatId("oc_demo123456");
    }
  };

  const handleRun = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!channelId) {
      setError("Select a channel first.");
      return;
    }
    if (!chatId.trim()) {
      setError("Enter a chat ID.");
      return;
    }
    setRunning(true);
    setError("");
    try {
      const out = await simulateRouting({
        channel_id: channelId,
        chat_id: chatId.trim(),
        chat_kind: chatKind,
        trigger_kind: triggerKind,
        sender_id: senderId.trim() || null,
        is_operator: isOperator,
        use_llm: useLlm,
        text,
      });
      setResult(out);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Simulation failed.");
      setResult(null);
    } finally {
      setRunning(false);
    }
  };

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base text-foreground">Dry-run simulator</CardTitle>
        <p className="text-xs text-muted-foreground">
          Test how an inbound message flows through admission, R0 pruning, R1 tags, R2 rules, R3 affinity, and R4
          without writing to the database or starting any session.
        </p>
      </CardHeader>
      <CardContent className="space-y-4">
        <form onSubmit={handleRun} className="space-y-3">
          <div className="grid gap-3 sm:grid-cols-4">
            <div className="space-y-1">
              <label htmlFor={`${id}-sim-channel`} className={LABEL}>Channel</label>
              <select
                id={`${id}-sim-channel`}
                className={SELECT}
                value={channelId}
                onChange={(e) => handleChannelChange(e.target.value)}
              >
                {channels.length === 0 && <option value="">No channels</option>}
                {channels.map((c) => (
                  <option key={c.channel_id} value={c.channel_id}>
                    {c.display_name} ({c.channel_id})
                  </option>
                ))}
              </select>
            </div>
            <div className="space-y-1">
              <label htmlFor={`${id}-sim-chat`} className={LABEL}>Chat ID</label>
              <Input
                id={`${id}-sim-chat`}
                value={chatId}
                onChange={(e) => setChatId(e.target.value)}
                placeholder="oc_… or -100…"
                className="font-mono"
              />
            </div>
            <div className="space-y-1">
              <label htmlFor={`${id}-sim-chat-kind`} className={LABEL}>Chat kind</label>
              <select
                id={`${id}-sim-chat-kind`}
                className={SELECT}
                value={chatKind}
                onChange={(e) => setChatKind(e.target.value as RuleChatKind)}
              >
                <option value="group">Group</option>
                <option value="direct">Direct</option>
              </select>
            </div>
            <div className="space-y-1">
              <label htmlFor={`${id}-sim-trigger`} className={LABEL}>Trigger kind</label>
              <select
                id={`${id}-sim-trigger`}
                className={SELECT}
                value={triggerKind}
                onChange={(e) => setTriggerKind(e.target.value as RuleTriggerKind)}
              >
                <option value="mention">Mention (@bot)</option>
                <option value="ambient">Ambient</option>
                <option value="direct">Direct</option>
              </select>
            </div>
          </div>

          <div className="grid gap-3 sm:grid-cols-3">
            <div className="space-y-1">
              <label htmlFor={`${id}-sim-sender`} className={LABEL}>Sender ID (optional)</label>
              <Input
                id={`${id}-sim-sender`}
                value={senderId}
                onChange={(e) => setSenderId(e.target.value)}
                placeholder="ou_… or 12345"
                className="font-mono"
              />
            </div>
            <div className="flex items-end gap-4 pb-2 sm:col-span-2">
              <div className="flex items-center gap-2">
                <Switch checked={isOperator} onChange={setIsOperator} label="Simulate as operator" />
                <span className="text-xs text-muted-foreground">Operator sender</span>
              </div>
              <div className="flex items-center gap-2">
                <Switch checked={useLlm} onChange={setUseLlm} label="Allow R4 LLM call" />
                <span className="text-xs text-muted-foreground">Invoke R4 LLM</span>
              </div>
            </div>
          </div>

          <div className="space-y-1">
            <label htmlFor={`${id}-sim-text`} className={LABEL}>Message text</label>
            <Input
              id={`${id}-sim-text`}
              value={text}
              onChange={(e) => setText(e.target.value)}
              placeholder="e.g. P0 database latency spike on prod"
            />
          </div>

          <div className="flex flex-wrap items-center gap-3">
            <Button type="submit" size="sm" disabled={running || !channelId}>
              {running ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin motion-reduce:animate-none" aria-hidden="true" />
              ) : (
                <Play className="h-3.5 w-3.5" aria-hidden="true" />
              )}
              Run simulation
            </Button>
            {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
          </div>
        </form>

        {result && (
          <div aria-live="polite" className="space-y-2 rounded-md border border-border bg-muted/20 p-3 text-xs">
            <div className="flex flex-wrap items-center gap-2">
              <Badge variant={result.action === "route" ? "success" : "warning"}>
                {result.action === "route" ? (
                  <CheckCircle2 className="mr-1 h-3 w-3" aria-hidden="true" />
                ) : null}
                {result.action}
              </Badge>
              {result.manager_id && (
                <span className="font-medium text-foreground">
                  {managerNames.get(result.manager_id) ?? result.manager_id}{" "}
                  <code className="font-mono text-muted-foreground">({result.manager_id})</code>
                </span>
              )}
              <Badge variant="outline" className="font-mono text-[11px]">{result.route_layer}</Badge>
              {result.effective_scope_id && (
                <Badge variant="outline" className="font-mono text-[11px]">
                  scope: {result.effective_scope_id}
                </Badge>
              )}
              <span className="ml-auto font-mono text-[11px] tabular-nums text-muted-foreground">
                {result.latency_ms.toFixed(1)} ms
              </span>
            </div>
            <div className="grid gap-1.5 text-muted-foreground sm:grid-cols-2">
              <p>
                <span className="font-medium text-foreground">Reason:</span>{" "}
                <code className="font-mono">{result.reason}</code>
                {result.confidence !== null ? ` (conf ${result.confidence.toFixed(2)})` : ""}
              </p>
              <p>
                <span className="font-medium text-foreground">Matched rule:</span>{" "}
                {result.matched_rule_id ? (
                  <span>
                    {result.matched_rule_name ?? result.matched_rule_id}{" "}
                    <code className="font-mono">({result.matched_rule_id})</code>
                  </span>
                ) : (
                  "None"
                )}
              </p>
              <p>
                <span className="font-medium text-foreground">R0 eligible:</span>{" "}
                {result.r0_eligible_ids.length > 0 ? result.r0_eligible_ids.join(", ") : "None"}
              </p>
              <p>
                <span className="font-medium text-foreground">Auto pool:</span>{" "}
                {result.auto_pool_ids.length > 0 ? result.auto_pool_ids.join(", ") : "Empty"}
              </p>
            </div>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

export function RoutingSettingsSection() {
  const [channels, setChannels] = useState<ChannelConfig[]>([]);
  const [managers, setManagers] = useState<ManagerInfo[]>([]);
  const [loadError, setLoadError] = useState("");

  useEffect(() => {
    let alive = true;
    Promise.all([fetchChannelConfigs(), fetchManagers()])
      .then(([chs, mgrs]) => {
        if (!alive) return;
        setChannels(chs);
        setManagers(mgrs);
      })
      .catch((err) => {
        if (alive) setLoadError(err instanceof Error ? err.message : "Failed to load routing context.");
      });
    return () => {
      alive = false;
    };
  }, []);

  const managerNames = new Map(managers.map((m) => [m.id, m.name]));

  return (
    <div className="space-y-6">
      {loadError && <p role="alert" className="text-xs text-destructive">{loadError}</p>}
      <RoutingMetricsCard managerNames={managerNames} />
      <RoutingRulesCard channels={channels} managers={managers} managerNames={managerNames} />
      <RoutingSimulatorCard channels={channels} managerNames={managerNames} />
    </div>
  );
}
