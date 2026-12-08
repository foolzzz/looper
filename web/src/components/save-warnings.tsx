import { AlertTriangle } from "lucide-react";
import type { SaveWarning } from "@/lib/api";

const REASON_TEXT: Record<SaveWarning["reason"], string> = {
  price_blocks_cap:
    "模型缺少完整价格：设置费用上限后，以下用途在启动时会被拦截；未设上限的运行不受影响。",
};

/** A typed warning a save answered with. The save succeeded; only a capped launch refuses these uses. */
export function SaveWarningBanner({ warnings }: { warnings: SaveWarning[] }) {
  if (!warnings.length) return null;
  return (
    <div role="status" className="space-y-1 rounded-md border border-warning/40 bg-warning/10 px-3 py-2 text-xs">
      {warnings.map((warning) => (
        <div key={`${warning.reason}:${warning.use_ids.join(",")}`} className="flex items-start gap-2">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          <p className="break-words">
            {REASON_TEXT[warning.reason]}
            {warning.use_ids.length > 0 && (
              <span className="font-mono"> {warning.use_ids.join(", ")}</span>
            )}
          </p>
        </div>
      ))}
    </div>
  );
}
