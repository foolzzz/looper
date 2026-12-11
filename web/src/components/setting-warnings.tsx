import type { SettingWarning } from "@/lib/api";

const REASON_LABELS: Record<string, string> = {
  restricted_sessions_unsupported: "运行时不支持受限会话（仅平台工具）",
  task_manager_runtime_without_sandbox: "运行时没有 OS shell 沙箱（任务管家）",
  default_cannot_run_uses: "共享默认已保存，但无工具角色需单独配置",
};

/** A non-blocking warning returned with a successful settings save: the value was stored, with fixes to apply. */
export function SettingWarnings({ warnings }: { warnings: SettingWarning[] }) {
  if (warnings.length === 0) return null;
  return (
    <div role="status" data-setting-warnings="true"
         className="space-y-2 rounded-md border border-warning/50 bg-warning/10 px-3 py-2 text-sm text-foreground">
      {warnings.map((warning) => (
        <div key={warning.reason} className="space-y-1">
          <p className="font-medium">{REASON_LABELS[warning.reason] ?? warning.reason}</p>
          <p className="text-xs text-muted-foreground">{warning.message}</p>
          {warning.fixes.length > 0 && (
            <ul className="list-disc pl-5 text-xs">
              {warning.fixes.map((fix, index) => <li key={index}>{fix}</li>)}
            </ul>
          )}
        </div>
      ))}
    </div>
  );
}
