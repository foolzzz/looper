import { useCallback, useEffect, useState } from "react";
import { ShieldAlert, SlidersHorizontal, RotateCcw } from "lucide-react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import {
  fetchSmartRoutingConfig,
  listRoutingCircuits,
  resetRoutingCircuit,
  updateSmartRoutingConfig,
  type ResetTargetState,
  type RoutingCircuitRecord,
  type SmartRoutingConfig,
} from "@/lib/api-smart-routing";
import { fetchProfilesList, type AgentProfile } from "@/lib/api";
import { useLocale } from "@/lib/i18n";

const SELECT =
  "flex h-9 w-full rounded-md border border-input bg-transparent px-3 text-sm text-foreground shadow-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50";

export function SmartRoutingSettingsSection() {
  const { tx } = useLocale();
  const [config, setConfig] = useState<SmartRoutingConfig | null>(null);
  const [profiles, setProfiles] = useState<AgentProfile[]>([]);
  const [circuits, setCircuits] = useState<RoutingCircuitRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [resettingId, setResettingId] = useState<string | null>(null);
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const load = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError(null);
    try {
      const [cfg, profRes, circ] = await Promise.all([
        fetchSmartRoutingConfig(signal),
        fetchProfilesList(signal).catch(() => ({ profiles: [] as AgentProfile[] })),
        listRoutingCircuits({ limit: 20 }, signal).catch(() => ({ circuits: [], total: 0 })),
      ]);
      if (signal?.aborted) return;
      if (cfg && typeof cfg.enabled === "boolean" && cfg.phase_policy && cfg.circuit_breaker) {
        setConfig(cfg);
      }
      setProfiles(Array.isArray(profRes?.profiles) ? profRes.profiles : []);
      setCircuits(Array.isArray(circ?.circuits) ? circ.circuits : []);
    } catch (err) {
      if (signal?.aborted) return;
      setError(err instanceof Error ? err.message : "Failed to load smart routing config");
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  const handleSave = async () => {
    if (!config) return;
    setSaving(true);
    setError(null);
    setNotice(null);
    try {
      const saved = await updateSmartRoutingConfig({
        enabled: config.enabled,
        rollout_percent: config.rollout_percent,
        fast_profile_id: config.fast_profile_id,
        standard_profile_id: config.standard_profile_id,
        deep_profile_id: config.deep_profile_id,
        circuit_breaker: config.circuit_breaker,
      });
      setConfig(saved);
      setNotice(tx("智能路由配置已保存。", "Smart routing configuration saved."));
    } catch (err) {
      setError(err instanceof Error ? err.message : tx("保存失败", "Failed to save"));
    } finally {
      setSaving(false);
    }
  };

  const handleResetCircuit = async (breakId: string, targetState: ResetTargetState) => {
    setResettingId(breakId);
    setError(null);
    setNotice(null);
    try {
      const { circuit } = await resetRoutingCircuit(
        breakId,
        targetState,
        targetState === "half_open" ? "operator_half_open_probe" : "operator_manual_reset",
      );
      setCircuits((prev) => prev.map((item) => (item.break_id === breakId ? circuit : item)));
      setNotice(
        targetState === "half_open"
          ? tx("熔断器已切换为 5% 半开探针。", "Circuit moved to 5% half-open probe.")
          : tx("熔断器已复位为关闭状态。", "Circuit breaker reset to closed."),
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : tx("复位失败", "Failed to reset circuit"));
    } finally {
      setResettingId(null);
    }
  };

  const openCircuits = circuits.filter((c) => c.state !== "closed");

  return (
    <Card data-testid="smart-routing-settings-card">
      <CardHeader className="flex flex-row items-center justify-between gap-2">
        <div className="space-y-1">
          <CardTitle className="flex items-center gap-2 text-base">
            <SlidersHorizontal className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
            {tx("智能分级路由与防成本倒挂熔断", "Smart Tiered Routing & Circuit Breaker")}
          </CardTitle>
          <p className="text-xs text-muted-foreground">
            {tx(
              "按灰度比例将低难度阶段分流至快速 Agent Profile，拆解/诊断/终审锁定强模型，重试率上升或总花费反升时自动熔断回切。",
              "Canary-route low-complexity phases to a configured fast Agent Profile while locking planning/diagnosis/review on deep profiles, with automatic anti-cost-inversion circuit breaking.",
            )}
          </p>
        </div>
        {config && (
          <Badge variant={config.enabled ? "default" : "secondary"}>
            {config.enabled
              ? tx(`已开启 · ${config.rollout_percent}%`, `Enabled · ${config.rollout_percent}%`)
              : tx("默认关闭", "Disabled")}
          </Badge>
        )}
      </CardHeader>

      <CardContent className="space-y-4">
        {loading && <p className="text-xs text-muted-foreground">{tx("加载中…", "Loading…")}</p>}

        {error && (
          <div role="alert" className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
            {error}
          </div>
        )}

        {notice && (
          <div role="status" className="rounded-md border border-border bg-muted/40 px-3 py-2 text-xs text-foreground">
            {notice}
          </div>
        )}

        {config && (
          <>
            <div className="grid gap-3 sm:grid-cols-2">
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={config.enabled}
                  onChange={(e) => setConfig({ ...config, enabled: e.target.checked })}
                  data-testid="smart-routing-enabled"
                />
                <span>{tx("启用全局智能分级路由", "Enable global smart tiered routing")}</span>
              </label>

              <label className="block space-y-1 text-xs">
                <span className="text-muted-foreground">{tx("全局灰度百分比 (0-100%)", "Global canary rollout (0-100%)")}</span>
                <Input
                  type="number"
                  min={0}
                  max={100}
                  value={config.rollout_percent}
                  onChange={(e) => {
                    const next = Math.max(0, Math.min(100, Number(e.target.value) || 0));
                    setConfig({ ...config, rollout_percent: next });
                  }}
                  data-testid="smart-routing-rollout"
                />
              </label>
            </div>

            <div className="grid gap-3 sm:grid-cols-3">
              {(["fast_profile_id", "standard_profile_id", "deep_profile_id"] as const).map((field) => {
                const label =
                  field === "fast_profile_id"
                    ? tx("快速档 Profile (Fast)", "Fast tier profile")
                    : field === "standard_profile_id"
                      ? tx("标准档 Profile (Standard)", "Standard tier profile")
                      : tx("强模型档 Profile (Deep)", "Deep tier profile");
                return (
                  <label key={field} className="block space-y-1 text-xs">
                    <span className="text-muted-foreground">{label}</span>
                    <select
                      className={SELECT}
                      value={config[field] ?? ""}
                      onChange={(e) => setConfig({ ...config, [field]: e.target.value || null })}
                      data-testid={`smart-routing-${field}`}
                    >
                      <option value="">{tx("未绑定（沿用基线）", "Unset (use baseline)")}</option>
                      {profiles.map((profile) => (
                        <option key={profile.profile_id} value={profile.profile_id}>
                          {profile.name}
                        </option>
                      ))}
                    </select>
                  </label>
                );
              })}
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
              <button
                type="button"
                onClick={() => setShowAdvanced((v) => !v)}
                className="text-xs font-medium text-muted-foreground underline underline-offset-2 hover:text-foreground"
              >
                {showAdvanced
                  ? tx("收起熔断阈值与阶段策略", "Hide circuit thresholds & phase policy")
                  : tx("展开熔断阈值与阶段策略", "Show circuit thresholds & phase policy")}
              </button>
              <Button size="sm" onClick={handleSave} disabled={saving} data-testid="smart-routing-save">
                {saving ? tx("保存中…", "Saving…") : tx("保存路由配置", "Save routing settings")}
              </Button>
            </div>

            {showAdvanced && (
              <div className="space-y-3 rounded-md border border-border bg-muted/20 p-3 text-xs">
                <div className="grid gap-3 sm:grid-cols-3">
                  <label className="block space-y-1">
                    <span className="text-muted-foreground">{tx("最小评估样本数", "Min samples")}</span>
                    <Input
                      type="number"
                      min={1}
                      max={10000}
                      value={config.circuit_breaker.min_samples}
                      onChange={(e) =>
                        setConfig({
                          ...config,
                          circuit_breaker: {
                            ...config.circuit_breaker,
                            min_samples: Math.max(1, Number(e.target.value) || 10),
                          },
                        })
                      }
                    />
                  </label>
                  <label className="block space-y-1">
                    <span className="text-muted-foreground">{tx("重试率退化阈值", "Max retry delta")}</span>
                    <Input
                      type="number"
                      step={0.01}
                      min={0}
                      max={1}
                      value={config.circuit_breaker.max_retry_rate_delta}
                      onChange={(e) =>
                        setConfig({
                          ...config,
                          circuit_breaker: {
                            ...config.circuit_breaker,
                            max_retry_rate_delta: Math.max(0, Math.min(1, Number(e.target.value) || 0)),
                          },
                        })
                      }
                    />
                  </label>
                  <label className="block space-y-1">
                    <span className="text-muted-foreground">{tx("成本倒挂倍率阈值", "Max cost inversion ratio")}</span>
                    <Input
                      type="number"
                      step={0.01}
                      min={1}
                      max={10}
                      value={config.circuit_breaker.max_cost_inversion_ratio}
                      onChange={(e) =>
                        setConfig({
                          ...config,
                          circuit_breaker: {
                            ...config.circuit_breaker,
                            max_cost_inversion_ratio: Math.max(1, Number(e.target.value) || 1.05),
                          },
                        })
                      }
                    />
                  </label>
                </div>
                <p className="text-muted-foreground">
                  {tx("允许快速档阶段：", "Fast-eligible phases: ")}
                  <span className="font-mono">{config.phase_policy.allow_fast_phases.join(", ")}</span>
                </p>
                <p className="text-muted-foreground">
                  {tx("强模型锁定阶段：", "Locked deep phases: ")}
                  <span className="font-mono">{config.phase_policy.lock_deep_phases.join(", ")}</span>
                </p>
              </div>
            )}

            {openCircuits.length > 0 && (
              <div className="space-y-2 rounded-md border border-border bg-muted/20 p-3" data-testid="smart-routing-circuits">
                <div className="flex items-center gap-1.5 text-xs font-medium text-foreground">
                  <ShieldAlert className="h-3.5 w-3.5 text-destructive" aria-hidden="true" />
                  {tx(`活跃熔断器 (${openCircuits.length})`, `Active circuit breakers (${openCircuits.length})`)}
                </div>
                <div className="space-y-2">
                  {openCircuits.map((circuit) => (
                    <div
                      key={circuit.break_id}
                      className="flex flex-col gap-2 rounded border border-border bg-background p-2.5 text-xs sm:flex-row sm:items-center sm:justify-between"
                    >
                      <div className="space-y-0.5">
                        <div className="flex flex-wrap items-center gap-1.5 font-medium">
                          <span>{circuit.project_id}</span>
                          <span className="text-muted-foreground">/</span>
                          <span>{circuit.use_id}</span>
                          <Badge variant={circuit.state === "open" ? "destructive" : "secondary"}>
                            {circuit.state}
                          </Badge>
                          <span className="font-mono text-[11px] text-muted-foreground">{circuit.trigger_reason}</span>
                        </div>
                        <p className="text-muted-foreground">
                          {circuit.from_profile_id} → {circuit.fallback_profile_id} · n={circuit.sample_size}
                          {circuit.sample_task_ids.length > 0 && (
                            <> · {tx("负样本线索：", "Eval leads: ")}{circuit.sample_task_ids.join(", ")}</>
                          )}
                        </p>
                      </div>
                      <div className="flex shrink-0 items-center gap-1.5">
                        {circuit.state === "open" && (
                          <Button
                            size="sm"
                            variant="outline"
                            disabled={resettingId === circuit.break_id}
                            onClick={() => handleResetCircuit(circuit.break_id, "half_open")}
                            data-testid={`circuit-half-open-${circuit.break_id}`}
                          >
                            {tx("5% 探针", "5% probe")}
                          </Button>
                        )}
                        <Button
                          size="sm"
                          variant="outline"
                          disabled={resettingId === circuit.break_id}
                          onClick={() => handleResetCircuit(circuit.break_id, "closed")}
                          data-testid={`circuit-reset-${circuit.break_id}`}
                        >
                          <RotateCcw className="mr-1 h-3 w-3" aria-hidden="true" />
                          {tx("复位", "Reset")}
                        </Button>
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </>
        )}
      </CardContent>
    </Card>
  );
}
