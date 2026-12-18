import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { useLocale } from "@/lib/i18n";
import { fetchMetricsAlerts, updateMetricsAlerts, type MetricsAlertsSettings } from "@/lib/metrics-alerts";
import { startRealtimeTopic } from "@/lib/polling";
import { errorText } from "@/lib/use-action";
import type { V1PendingConfirmation } from "@/lib/v1";

/** Operator-only alert settings, separate from the metric figures and their filters. */
export function MetricsAlertsControl() {
  const { tx } = useLocale();
  const [settings, setSettings] = useState<MetricsAlertsSettings | null>(null);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [saving, setSaving] = useState(false);
  const [pending, setPending] = useState<{ enabled: boolean; confirmation: V1PendingConfirmation } | null>(null);

  useEffect(() => startRealtimeTopic(["system.changed", "attention.changed"], async (signal) => {
    try {
      const answer = await fetchMetricsAlerts(signal);
      if (!signal.aborted) { setSettings(answer); setError(""); }
    } catch (err) {
      if (!signal.aborted) setError(errorText(err));
    }
  }, { fallbackPollMs: 60_000 }), [attempt]);

  const save = async (enabled: boolean, confirmation?: V1PendingConfirmation) => {
    setSaving(true); setError("");
    try {
      const answer = await updateMetricsAlerts(enabled, confirmation);
      if ("status" in answer) setPending({ enabled, confirmation: answer });
      else { setSettings(answer); setPending(null); }
    } catch (err) { setError(errorText(err)); }
    finally { setSaving(false); }
  };

  return (
    <div role="group" aria-label={tx("质量告警设置", "Quality alert settings")} className="mt-3 space-y-2 border-t border-border pt-3">
      <div className="flex items-center justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <p className="text-xs font-medium">
            {tx("质量回退告警", "Quality regression alerts")}
            {settings ? ` · ${settings.enabled ? tx("已开启", "On") : tx("已关闭", "Off")}` : ""}
          </p>
          <p className="text-xs text-muted-foreground">
            {tx(
              "每天检查质量回退，触发时向告警会话提醒；送达层开启时遵守免打扰和每日上限。",
              "Checks for quality regressions daily and notifies the alert chat when triggered; respects quiet hours and daily caps when delivery is enabled.",
            )}
          </p>
          <p className="text-xs text-muted-foreground">
            {settings
              ? settings.last_checked
                ? tx(`上次检查：${settings.last_checked}`, `Last checked: ${settings.last_checked}`)
                : tx("尚未检查", "Not checked yet")
              : tx("读取中…", "Loading…")}
          </p>
        </div>
        <Switch checked={settings?.enabled ?? false} label={tx("质量回退告警", "Quality regression alerts")} disabled={!settings || saving || !!pending}
          onChange={(enabled) => void save(enabled)} />
      </div>
      {pending && <div role="group" aria-label={tx("确认质量告警设置", "Confirm quality alert settings")} className="space-y-2 rounded-md border border-border p-3">
        <p className="break-words text-xs">{pending.confirmation.impact}</p>
        <div className="flex flex-wrap gap-2">
          <Button size="sm" disabled={saving} onClick={() => void save(pending.enabled, pending.confirmation)}>{tx("确认", "Confirm")}</Button>
          <Button size="sm" variant="outline" disabled={saving} onClick={() => setPending(null)}>{tx("取消", "Cancel")}</Button>
        </div>
      </div>}
      {error && <div className="space-y-2">
        <p role="alert" className="break-words text-xs text-destructive">{tx(`质量告警设置：${error}`, `Quality alert settings: ${error}`)}</p>
        {!settings && <Button size="sm" variant="outline" onClick={() => setAttempt((value) => value + 1)}>{tx("重试", "Retry")}</Button>}
      </div>}
    </div>
  );
}
