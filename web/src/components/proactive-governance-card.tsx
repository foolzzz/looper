import { useId, useState } from "react";
import { Archive, Eye, Loader2, ShieldCheck } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { callV1 } from "@/lib/v1";
import { errorText } from "@/lib/use-action";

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

const SELECT =
  "w-full rounded-md border border-input bg-transparent px-3 py-1.5 text-sm text-foreground " +
  "pointer-coarse:h-11 pointer-coarse:text-base focus:outline-none focus:ring-2 focus:ring-primary/50";

function formatHour(hour: number): string {
  return `${String(hour).padStart(2, "0")}:00`;
}

/** One-click Digital Employee proactive governance preset & audited stale attention bulk-ack card. */
export function ProactiveGovernanceCard() {
  const id = useId();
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

  const parsePresetInputs = () => {
    const start = Number(quietStart.trim());
    const end = Number(quietEnd.trim());
    const cap = Number(dailyCap.trim());
    if (!Number.isInteger(start) || start < 0 || start > 23) {
      throw new Error("免打扰开始小时必须是 0 到 23 的整数。");
    }
    if (!Number.isInteger(end) || end < 0 || end > 23) {
      throw new Error("免打扰结束小时必须是 0 到 23 的整数。");
    }
    if (start === end) {
      throw new Error("免打扰开始与结束时间不能相同。");
    }
    if (!Number.isInteger(cap) || cap < 0 || cap > 100) {
      throw new Error("每日私聊主动消息上限必须是 0 到 100 的整数。");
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
      }
    } catch (err) {
      setPresetError(errorText(err));
    } finally {
      setPresetBusy(false);
    }
  };

  const runStaleAck = async (dryRun: boolean) => {
    setStaleError("");
    const hours = Number(staleHours.trim());
    if (!Number.isInteger(hours) || hours < 1 || hours > 8760) {
      setStaleError("小时阈值必须是 1 到 8760 的整数。");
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

  const parsedStart = Number.isInteger(Number(quietStart)) && Number(quietStart) >= 0 && Number(quietStart) <= 23 ? Number(quietStart) : 22;
  const parsedEnd = Number.isInteger(Number(quietEnd)) && Number(quietEnd) >= 0 && Number(quietEnd) <= 23 ? Number(quietEnd) : 8;
  const parsedCap = Number.isInteger(Number(dailyCap)) && Number(dailyCap) >= 0 && Number(dailyCap) <= 100 ? Number(dailyCap) : 5;
  const parsedHours = Number.isInteger(Number(staleHours)) && Number(staleHours) >= 1 ? Number(staleHours) : 72;

  const primaryButtonLabel =
    `启用数字员工主动治理预设（${formatHour(parsedStart)}–${formatHour(parsedEnd)} 免打扰 · 每日 ≤${parsedCap} 条` +
    `${morningBriefEnabled ? " · 工作日晨报" : ""}）`;

  return (
    <Card className="min-w-0 space-y-5 p-5">
      <div className="space-y-1">
        <div className="flex flex-wrap items-center gap-2">
          <ShieldCheck className="h-4 w-4 text-primary" aria-hidden="true" />
          <h2 className="text-base font-semibold">数字员工主动治理预设</h2>
          <Badge variant="outline">一键原子生效</Badge>
        </div>
        <p className="text-xs text-muted-foreground">
          一次性原子配置主动投递免打扰窗口、每日私聊限流、工作日晨报、事件分流、分会话隔离、入站消息合并与中途并入；可先执行 Dry-Run 预览全部键值差异。
        </p>
      </div>

      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <div className="space-y-1">
          <label htmlFor={`${id}-preset`} className="block text-xs font-medium text-muted-foreground">治理预设</label>
          <select
            id={`${id}-preset`}
            value={preset}
            disabled={presetBusy}
            className={SELECT}
            onChange={(event) => setPreset(event.target.value as ProactivePresetName)}
          >
            <option value="digital_employee_balanced">数字员工均衡模式（推荐）</option>
            <option value="quiet_only">仅免打扰与每日限流</option>
          </select>
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-quiet-start`} className="block text-xs font-medium text-muted-foreground">免打扰开始（时）</label>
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
          <label htmlFor={`${id}-quiet-end`} className="block text-xs font-medium text-muted-foreground">免打扰结束（时）</label>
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
          <label htmlFor={`${id}-daily-cap`} className="block text-xs font-medium text-muted-foreground">每日私聊主动上限</label>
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
          label="预设中启用工作日晨报"
          checked={morningBriefEnabled}
          disabled={presetBusy}
          onChange={setMorningBriefEnabled}
        />
        <span>预设中启用工作日晨报与昨日任务摘要</span>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <Button type="button" disabled={presetBusy} onClick={() => void runPreset(false)}>
          {presetBusy && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
          {primaryButtonLabel}
        </Button>
        <Button type="button" variant="outline" disabled={presetBusy} onClick={() => void runPreset(true)}>
          <Eye className="h-3.5 w-3.5" aria-hidden="true" />
          预览变更（Dry-Run）
        </Button>
      </div>

      {presetError && <p role="alert" className="break-words text-sm text-destructive">{presetError}</p>}

      {presetResult && (
        <div role="status" className="space-y-2 rounded-md border border-border bg-muted/30 p-3 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="font-medium text-foreground">
              {presetResult.dry_run
                ? `预览结果（${presetResult.preset}）：未写入，共 ${presetResult.changes.filter((c) => c.changed).length} 项将变更`
                : `已原子应用预设（${presetResult.preset}），更新 ${presetResult.changes.filter((c) => c.changed).length} 项配置`}
            </span>
            <Badge variant={presetResult.applied ? "success" : "outline"}>
              {presetResult.applied ? "已生效" : "Dry-Run"}
            </Badge>
          </div>
          <ul className="space-y-1 font-mono text-[11px] text-muted-foreground">
            {presetResult.changes.map((change) => (
              <li key={change.key} className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-foreground">{change.key}</span>
                <span>
                  {change.before ?? "(默认)"} → <strong className="text-foreground">{change.after}</strong>
                  {change.changed ? " · 变更" : " · 不变"}
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}

      <div className="space-y-3 border-t border-border pt-4">
        <div className="space-y-1">
          <h3 className="text-sm font-semibold">陈旧待办批量归档</h3>
          <p className="text-xs text-muted-foreground">
            仅在提醒层批量确认（ack）历史可归档的待办条目并记录审计批次号，绝不删除任何底层任务、用户关卡或定时任务。
          </p>
        </div>
        <div className="flex flex-wrap items-end gap-2">
          <div className="w-32 space-y-1">
            <label htmlFor={`${id}-stale-hours`} className="block text-xs font-medium text-muted-foreground">超过小时数</label>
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
          <Button type="button" variant="outline" disabled={staleBusy} onClick={() => void runStaleAck(false)}>
            {staleBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" /> : <Archive className="h-3.5 w-3.5" aria-hidden="true" />}
            {`归档 ${parsedHours} 小时前陈旧待办`}
          </Button>
          <Button type="button" variant="ghost" disabled={staleBusy} onClick={() => void runStaleAck(true)}>
            预览数量
          </Button>
        </div>
        {staleError && <p role="alert" className="break-words text-sm text-destructive">{staleError}</p>}
        {staleResult && (
          <div role="status" className="space-y-1 rounded-md border border-border bg-muted/30 px-3 py-2 text-xs text-muted-foreground">
            <p className="font-medium text-foreground">
              {staleResult.dry_run
                ? `预览：发现 ${staleResult.count} 条超过 ${staleResult.older_than_hours} 小时的可归档待办（未修改）`
                : `已归档 ${staleResult.count} 条超过 ${staleResult.older_than_hours} 小时的陈旧待办${staleResult.batch_id ? `（批次 ${staleResult.batch_id.slice(0, 8)}）` : ""}`}
            </p>
            {Object.keys(staleResult.by_kind).length > 0 && (
              <p>
                分类统计：{Object.entries(staleResult.by_kind).map(([kind, count]) => `${kind}: ${count}`).join(" · ")}
              </p>
            )}
          </div>
        )}
      </div>
    </Card>
  );
}
