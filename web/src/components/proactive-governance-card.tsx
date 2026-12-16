import { useId, useState } from "react";
import { Archive, Check, Eye, Loader2, ShieldCheck } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { useWorkLocale } from "@/lib/i18n";
import { callV1 } from "@/lib/v1";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

export type ProactivePresetName = "digital_employee_balanced" | "quiet_only";

export interface PresetSettingChange {
  key: string;
  before: string | null;
  after: string;
  changed: boolean;
}

export interface ApplyPresetResult {
  applied: boolean;
  dry_run: boolean;
  preset: ProactivePresetName;
  changes: PresetSettingChange[];
}

export interface StaleAttentionAckItem {
  key: string;
  kind: string;
  title: string;
}

export interface AcknowledgeStaleResult {
  applied: boolean;
  dry_run: boolean;
  older_than_hours: number;
  cutoff: string;
  batch_id: string | null;
  count: number;
  by_kind: Record<string, number>;
  acknowledged: StaleAttentionAckItem[];
  skipped_sections: { kind: string; state: string }[];
}

interface QuickProfileSpec {
  id: "quiet" | "balanced" | "high_alert";
  preset: ProactivePresetName;
  quietStart: string;
  quietEnd: string;
  dailyCap: string;
  morningBriefEnabled: boolean;
  zhLabel: string;
  enLabel: string;
  zhSummary: string;
  enSummary: string;
}

const QUICK_PROFILES: QuickProfileSpec[] = [
  {
    id: "quiet",
    preset: "quiet_only",
    quietStart: "22",
    quietEnd: "8",
    dailyCap: "0",
    morningBriefEnabled: false,
    zhLabel: "安静托管",
    enLabel: "Quiet",
    zhSummary: "22:00–08:00 · 每日 0 条 · 关闭晨报",
    enSummary: "22:00–08:00 · 0/day · Brief off",
  },
  {
    id: "balanced",
    preset: "digital_employee_balanced",
    quietStart: "22",
    quietEnd: "8",
    dailyCap: "5",
    morningBriefEnabled: true,
    zhLabel: "标准办公",
    enLabel: "Balanced",
    zhSummary: "22:00–08:00 · 每日 ≤5 条 · 开启晨报",
    enSummary: "22:00–08:00 · ≤5/day · Brief on",
  },
  {
    id: "high_alert",
    preset: "digital_employee_balanced",
    quietStart: "23",
    quietEnd: "7",
    dailyCap: "15",
    morningBriefEnabled: true,
    zhLabel: "高敏值守",
    enLabel: "High-Alert",
    zhSummary: "23:00–07:00 · 每日 ≤15 条 · 开启晨报",
    enSummary: "23:00–07:00 · ≤15/day · Brief on",
  },
];

interface AttentionHorizonPreset {
  hours: number;
  zhLabel: string;
  enLabel: string;
}

const ATTENTION_HORIZONS: AttentionHorizonPreset[] = [
  { hours: 24, zhLabel: "24h+", enLabel: "24h+" },
  { hours: 72, zhLabel: "72h+", enLabel: "72h+" },
  { hours: 1, zhLabel: "1h+ 全部积压", enLabel: "All (1h+)" },
];

const SELECT =
  "w-full rounded-md border border-input bg-transparent px-3 py-1.5 text-sm text-foreground " +
  "pointer-coarse:h-11 pointer-coarse:text-base focus:outline-none focus:ring-2 focus:ring-primary/50";

function formatHour(hour: number): string {
  return `${String(hour).padStart(2, "0")}:00`;
}

/** One-click Digital Employee proactive governance preset & audited stale attention bulk-ack card. */
export function ProactiveGovernanceCard({
  onApplied,
}: {
  onApplied?: () => void;
} = {}) {
  const id = useId();
  const { tx } = useWorkLocale();
  const [preset, setPreset] = useState<ProactivePresetName>("digital_employee_balanced");
  const [quietStart, setQuietStart] = useState("22");
  const [quietEnd, setQuietEnd] = useState("8");
  const [dailyCap, setDailyCap] = useState("5");
  const [morningBriefEnabled, setMorningBriefEnabled] = useState(true);
  const [presetBusy, setPresetBusy] = useState(false);
  const [presetError, setPresetError] = useState("");
  const [presetResult, setPresetResult] = useState<ApplyPresetResult | null>(null);

  const [staleHours, setStaleHours] = useState("72");
  const [staleBusy, setStaleBusy] = useState(false);
  const [staleError, setStaleError] = useState("");
  const [staleResult, setStaleResult] = useState<AcknowledgeStaleResult | null>(null);

  const selectQuickProfile = (profile: QuickProfileSpec) => {
    setPreset(profile.preset);
    setQuietStart(profile.quietStart);
    setQuietEnd(profile.quietEnd);
    setDailyCap(profile.dailyCap);
    setMorningBriefEnabled(profile.morningBriefEnabled);
    setPresetError("");
  };

  const isProfileActive = (profile: QuickProfileSpec) =>
    preset === profile.preset
    && quietStart.trim() === profile.quietStart
    && quietEnd.trim() === profile.quietEnd
    && dailyCap.trim() === profile.dailyCap
    && morningBriefEnabled === profile.morningBriefEnabled;

  const parsePresetInputs = () => {
    const start = Number(quietStart.trim());
    const end = Number(quietEnd.trim());
    const cap = Number(dailyCap.trim());
    if (!Number.isInteger(start) || start < 0 || start > 23) {
      throw new Error(tx("免打扰开始小时必须是 0 到 23 的整数。", "Quiet hours start must be an integer from 0 to 23."));
    }
    if (!Number.isInteger(end) || end < 0 || end > 23) {
      throw new Error(tx("免打扰结束小时必须是 0 到 23 的整数。", "Quiet hours end must be an integer from 0 to 23."));
    }
    if (start === end) {
      throw new Error(tx("免打扰开始与结束时间不能相同。", "Quiet hours start and end cannot be the same."));
    }
    if (!Number.isInteger(cap) || cap < 0 || cap > 100) {
      throw new Error(tx("每日私聊主动消息上限必须是 0 到 100 的整数。", "Daily proactive DM cap must be an integer from 0 to 100."));
    }
    return { start, end, cap };
  };

  const runPreset = async (dryRun: boolean) => {
    setPresetError("");
    let parsed: { start: number; end: number; cap: number };
    try {
      parsed = parsePresetInputs();
    } catch (err) {
      setPresetError(errorText(err));
      return;
    }
    setPresetBusy(true);
    try {
      const value = await callV1<ApplyPresetResult>("/api/v1/proactive_delivery/apply_preset", {
        preset,
        quiet_start_hour: parsed.start,
        quiet_end_hour: parsed.end,
        daily_dm_cap: parsed.cap,
        morning_brief_enabled: morningBriefEnabled,
        dry_run: dryRun,
      });
      if ("status" in value) {
        setPresetError(value.impact);
      } else {
        setPresetResult(value);
        if (!dryRun && value.applied) {
          onApplied?.();
        }
      }
    } catch (err) {
      setPresetError(errorText(err));
    } finally {
      setPresetBusy(false);
    }
  };

  const runStaleAck = async (dryRun: boolean, overrideHours?: number) => {
    setStaleError("");
    const hours = overrideHours ?? Number(staleHours.trim());
    if (!Number.isInteger(hours) || hours < 1 || hours > 8760) {
      setStaleError(tx("小时阈值必须是 1 到 8760 的整数。", "Hours threshold must be an integer from 1 to 8760."));
      return;
    }
    setStaleBusy(true);
    try {
      const value = await callV1<AcknowledgeStaleResult>("/api/v1/attention/acknowledge_stale", {
        older_than_hours: hours,
        dry_run: dryRun,
      });
      if ("status" in value) {
        setStaleError(value.impact);
      } else {
        setStaleResult(value);
      }
    } catch (err) {
      setStaleError(errorText(err));
    } finally {
      setStaleBusy(false);
    }
  };

  const handleQuickHorizonPreview = (hours: number) => {
    setStaleHours(String(hours));
    void runStaleAck(true, hours);
  };

  const parsedStart = Number.isInteger(Number(quietStart)) && Number(quietStart) >= 0 && Number(quietStart) <= 23 ? Number(quietStart) : 22;
  const parsedEnd = Number.isInteger(Number(quietEnd)) && Number(quietEnd) >= 0 && Number(quietEnd) <= 23 ? Number(quietEnd) : 8;
  const parsedCap = Number.isInteger(Number(dailyCap)) && Number(dailyCap) >= 0 && Number(dailyCap) <= 100 ? Number(dailyCap) : 5;
  const parsedHours = Number.isInteger(Number(staleHours)) && Number(staleHours) >= 1 ? Number(staleHours) : 72;

  const primaryButtonLabel = tx(
    `启用数字员工主动治理预设（${formatHour(parsedStart)}–${formatHour(parsedEnd)} 免打扰 · 每日 ≤${parsedCap} 条` +
      `${morningBriefEnabled ? " · 工作日晨报" : ""}）`,
    `Apply proactive governance preset (${formatHour(parsedStart)}–${formatHour(parsedEnd)} DND · ≤${parsedCap}/day` +
      `${morningBriefEnabled ? " · Morning brief" : ""})`,
  );

  return (
    <Card className="min-w-0 space-y-5 p-5">
      <div className="space-y-1">
        <div className="flex flex-wrap items-center gap-2">
          <ShieldCheck className="h-4 w-4 text-primary" aria-hidden="true" />
          <h2 className="text-base font-semibold">
            {tx("数字员工主动治理预设", "Digital Employee Proactive Governance Presets")}
          </h2>
          <Badge variant="outline">{tx("一键原子生效", "Atomic 1-click apply")}</Badge>
        </div>
        <p className="text-xs text-muted-foreground">
          {tx(
            "一次性原子配置主动投递免打扰窗口、每日私聊限流、工作日晨报、事件分流、分会话隔离、入站消息合并与中途并入；可先执行 Dry-Run 预览全部键值差异。",
            "Atomically configure proactive quiet hours, daily DM cap, weekday morning brief, event triage, session routing, inbound coalescing, and mid-turn input; run a Dry-Run preview first to inspect every setting change.",
          )}
        </p>
      </div>

      <div className="space-y-1.5">
        <span className="block text-xs font-medium text-muted-foreground">
          {tx("快速治理档位", "Quick governance profiles")}
        </span>
        <div
          role="group"
          aria-label={tx("快速治理档位", "Quick governance profiles")}
          className="grid gap-2 sm:grid-cols-3"
        >
          {QUICK_PROFILES.map((profile) => {
            const active = isProfileActive(profile);
            return (
              <button
                key={profile.id}
                type="button"
                data-governance-profile={profile.id}
                aria-pressed={active}
                disabled={presetBusy}
                onClick={() => selectQuickProfile(profile)}
                className={cn(
                  "flex flex-col items-start gap-0.5 rounded-lg border px-3 py-2 text-left transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-50",
                  active
                    ? "border-primary/60 bg-primary/10 text-foreground"
                    : "border-border bg-muted/20 text-muted-foreground hover:bg-accent/60 hover:text-foreground",
                )}
              >
                <span className="text-xs font-semibold text-foreground">
                  {tx(profile.zhLabel, profile.enLabel)}
                </span>
                <span className="text-[11px] text-muted-foreground">
                  {tx(profile.zhSummary, profile.enSummary)}
                </span>
              </button>
            );
          })}
        </div>
      </div>

      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <div className="space-y-1">
          <label htmlFor={`${id}-preset`} className="block text-xs font-medium text-muted-foreground">
            {tx("治理预设", "Governance preset")}
          </label>
          <select
            id={`${id}-preset`}
            value={preset}
            disabled={presetBusy}
            className={SELECT}
            onChange={(event) => setPreset(event.target.value as ProactivePresetName)}
          >
            <option value="digital_employee_balanced">
              {tx("数字员工均衡模式（推荐）", "Balanced Digital Employee (recommended)")}
            </option>
            <option value="quiet_only">
              {tx("仅免打扰与每日限流", "Quiet hours & daily cap only")}
            </option>
          </select>
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-quiet-start`} className="block text-xs font-medium text-muted-foreground">
            {tx("免打扰开始（时）", "Quiet hours start (h)")}
          </label>
          <Input
            id={`${id}-quiet-start`}
            type="number"
            inputMode="numeric"
            min={0}
            max={23}
            value={quietStart}
            disabled={presetBusy}
            onChange={(event) => setQuietStart(event.target.value)}
          />
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-quiet-end`} className="block text-xs font-medium text-muted-foreground">
            {tx("免打扰结束（时）", "Quiet hours end (h)")}
          </label>
          <Input
            id={`${id}-quiet-end`}
            type="number"
            inputMode="numeric"
            min={0}
            max={23}
            value={quietEnd}
            disabled={presetBusy}
            onChange={(event) => setQuietEnd(event.target.value)}
          />
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-daily-cap`} className="block text-xs font-medium text-muted-foreground">
            {tx("每日私聊主动上限", "Daily proactive DM cap")}
          </label>
          <Input
            id={`${id}-daily-cap`}
            type="number"
            inputMode="numeric"
            min={0}
            max={100}
            value={dailyCap}
            disabled={presetBusy}
            onChange={(event) => setDailyCap(event.target.value)}
          />
        </div>
      </div>

      <div className="flex min-h-11 items-center gap-3 text-sm">
        <Switch
          label={tx("预设中启用工作日晨报", "Enable weekday morning brief in preset")}
          checked={morningBriefEnabled}
          disabled={presetBusy}
          onChange={setMorningBriefEnabled}
        />
        <span>{tx("预设中启用工作日晨报与昨日任务摘要", "Enable weekday morning brief & yesterday task summary")}</span>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <Button type="button" disabled={presetBusy} onClick={() => void runPreset(false)}>
          {presetBusy && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
          {primaryButtonLabel}
        </Button>
        <Button type="button" variant="outline" disabled={presetBusy} onClick={() => void runPreset(true)}>
          <Eye className="h-3.5 w-3.5" aria-hidden="true" />
          {tx("预览变更（Dry-Run）", "Preview changes (Dry-Run)")}
        </Button>
      </div>

      {presetError && <p role="alert" className="break-words text-sm text-destructive">{presetError}</p>}

      {presetResult && (
        <div role="status" className="space-y-2 rounded-md border border-border bg-muted/30 p-3 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="font-medium text-foreground">
              {presetResult.dry_run
                ? tx(
                    `预览结果（${presetResult.preset}）：未写入，共 ${presetResult.changes.filter((c) => c.changed).length} 项将变更`,
                    `Preview (${presetResult.preset}): not written, ${presetResult.changes.filter((c) => c.changed).length} setting(s) would change`,
                  )
                : tx(
                    `已原子应用预设（${presetResult.preset}），更新 ${presetResult.changes.filter((c) => c.changed).length} 项配置`,
                    `Atomically applied preset (${presetResult.preset}), updated ${presetResult.changes.filter((c) => c.changed).length} setting(s)`,
                  )}
            </span>
            <Badge variant={presetResult.applied ? "success" : "outline"}>
              {presetResult.applied ? tx("已生效", "Applied") : "Dry-Run"}
            </Badge>
          </div>
          <ul className="space-y-1 font-mono text-[11px] text-muted-foreground">
            {presetResult.changes.map((change) => (
              <li key={change.key} className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-foreground">{change.key}</span>
                <span>
                  {change.before ?? tx("(默认)", "(default)")} → <strong className="text-foreground">{change.after}</strong>
                  {change.changed ? tx(" · 变更", " · changed") : tx(" · 不变", " · unchanged")}
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}

      <div className="space-y-3 border-t border-border pt-4">
        <div className="space-y-1">
          <h3 className="text-sm font-semibold">
            {tx("陈旧待办批量归档", "Bulk-Archive Stale Attention Backlog")}
          </h3>
          <p className="text-xs text-muted-foreground">
            {tx(
              "仅在提醒层批量确认（ack）历史可归档的待办条目并记录审计批次号，绝不删除任何底层任务、用户关卡或定时任务。",
              "Marks historical ackable attention items as acknowledged in the reminder layer with an audit batch ID; never deletes underlying tasks, user gates, or schedules.",
            )}
          </p>
        </div>
        <div className="flex flex-wrap items-end gap-2">
          <div className="w-32 space-y-1">
            <label htmlFor={`${id}-stale-hours`} className="block text-xs font-medium text-muted-foreground">
              {tx("超过小时数", "Older than (hours)")}
            </label>
            <Input
              id={`${id}-stale-hours`}
              type="number"
              inputMode="numeric"
              min={1}
              max={8760}
              value={staleHours}
              disabled={staleBusy}
              onChange={(event) => setStaleHours(event.target.value)}
            />
          </div>
          <div
            role="group"
            aria-label={tx("快捷积压时间窗口", "Quick backlog horizons")}
            className="flex flex-wrap items-center gap-1.5"
          >
            {ATTENTION_HORIZONS.map((horizon) => {
              const selected = parsedHours === horizon.hours;
              return (
                <Button
                  key={horizon.hours}
                  type="button"
                  size="sm"
                  data-stale-horizon={String(horizon.hours)}
                  variant="outline"
                  aria-pressed={selected}
                  className={cn(selected && "border-primary/60 bg-primary/10 text-foreground")}
                  disabled={staleBusy}
                  onClick={() => handleQuickHorizonPreview(horizon.hours)}
                >
                  {tx(horizon.zhLabel, horizon.enLabel)}
                </Button>
              );
            })}
          </div>
          <Button type="button" variant="outline" disabled={staleBusy} onClick={() => void runStaleAck(false)}>
            {staleBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" /> : <Archive className="h-3.5 w-3.5" aria-hidden="true" />}
            {tx(`归档 ${parsedHours} 小时前陈旧待办`, `Archive items older than ${parsedHours}h`)}
          </Button>
          <Button type="button" variant="ghost" disabled={staleBusy} onClick={() => void runStaleAck(true)}>
            {tx("预览数量", "Preview count")}
          </Button>
        </div>
        {staleError && <p role="alert" className="break-words text-sm text-destructive">{staleError}</p>}
        {staleResult && (
          <div role="status" className="space-y-2 rounded-md border border-border bg-muted/30 px-3 py-2 text-xs text-muted-foreground">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <p className="font-medium text-foreground">
                {staleResult.dry_run
                  ? tx(
                      `预览：发现 ${staleResult.count} 条超过 ${staleResult.older_than_hours} 小时的可归档待办（未修改）`,
                      `Preview: found ${staleResult.count} archivable item(s) older than ${staleResult.older_than_hours}h (not modified)`,
                    )
                  : tx(
                      `已归档 ${staleResult.count} 条超过 ${staleResult.older_than_hours} 小时的陈旧待办${staleResult.batch_id ? `（批次 ${staleResult.batch_id.slice(0, 8)}）` : ""}`,
                      `Archived ${staleResult.count} stale item(s) older than ${staleResult.older_than_hours}h${staleResult.batch_id ? ` (batch ${staleResult.batch_id.slice(0, 8)})` : ""}`,
                    )}
              </p>
              {staleResult.dry_run && staleResult.count > 0 && (
                <Button
                  type="button"
                  size="sm"
                  data-confirm-stale-ack=""
                  disabled={staleBusy}
                  onClick={() => void runStaleAck(false, staleResult.older_than_hours)}
                >
                  <Check className="h-3.5 w-3.5" aria-hidden="true" />
                  {tx(`确认归档这 ${staleResult.count} 条待办`, `Confirm & archive ${staleResult.count} item(s)`)}
                </Button>
              )}
            </div>
            {Object.keys(staleResult.by_kind).length > 0 && (
              <p>
                {tx("分类统计：", "Breakdown: ")}
                {Object.entries(staleResult.by_kind).map(([kind, count]) => `${kind}: ${count}`).join(" · ")}
              </p>
            )}
          </div>
        )}
      </div>
    </Card>
  );
}
