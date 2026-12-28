import { useState } from "react";
import { ArrowRight, CalendarClock, ChevronDown, ChevronRight, Sliders, Zap } from "lucide-react";
import { AutomationsPanel } from "@/components/automations-panel";
import { useWorkLocale } from "@/lib/i18n";

/**
 * Unified Automations view (#automations and #work/view/automations).
 * Reuses AutomationsPanel as single source of truth and provides a collapsed-by-default
 * bridge to the legacy Schedules page (#schedules).
 */
export function AutomationsPage() {
  const { tx } = useWorkLocale();
  const [legacyOpen, setLegacyOpen] = useState(false);

  return (
    <div data-automations-page="" className="mx-auto max-w-5xl space-y-5 p-4 sm:p-6">
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <h1 className="flex items-center gap-2 text-xl font-semibold text-foreground">
            <Zap className="h-5 w-5 shrink-0 text-primary" aria-hidden="true" />
            <span>{tx("自动化", "Automations")}</span>
          </h1>
          <p className="text-xs text-muted-foreground">
            {tx(
              "统一管理事件驱动自动化、PR 监控（Watch PR）与定时调度入口。",
              "Manage event-driven automations, PR watches, and recurring schedules in one place.",
            )}
          </p>
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-2">
          <a
            href="#settings/scheduler"
            className="inline-flex h-8 items-center gap-1.5 rounded-md border border-border bg-card px-2.5 text-xs font-medium text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11"
          >
            <Sliders className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{tx("调度器设置", "Scheduler settings")}</span>
          </a>
        </div>
      </header>

      <AutomationsPanel showUnavailableFallback />

      <section
        aria-label={tx("历史定时任务对照", "Legacy Schedules reference")}
        className="rounded-lg border border-border bg-card px-4 py-3"
      >
        <button
          type="button"
          onClick={() => setLegacyOpen((prev) => !prev)}
          aria-expanded={legacyOpen}
          data-legacy-schedules-toggle=""
          className="flex w-full items-center justify-between gap-2 text-left text-xs font-medium text-muted-foreground transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
        >
          <span className="inline-flex items-center gap-1.5">
            {legacyOpen ? (
              <ChevronDown className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            ) : (
              <ChevronRight className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            )}
            <CalendarClock className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <span>{tx("历史定时任务（Legacy Schedules）", "Legacy Schedules")}</span>
          </span>
          <span className="text-[11px] text-muted-foreground">
            {legacyOpen ? tx("收起", "Hide") : tx("展开", "Show")}
          </span>
        </button>

        {legacyOpen && (
          <div className="mt-3 flex flex-wrap items-center justify-between gap-3 border-t border-border/70 pt-3 text-xs text-muted-foreground">
            <p className="min-w-0 flex-1 break-words">
              {tx(
                "按项目配置的旧版定时任务（Schedules）继续保留并完全兼容，可随时打开旧版页面查看或手动触发。",
                "Project-scoped legacy Schedules remain fully functional. Open the legacy Schedules view to inspect or trigger them directly.",
              )}
            </p>
            <a
              href="#schedules"
              className="inline-flex h-8 shrink-0 items-center gap-1 rounded-md border border-border bg-background px-3 font-medium text-primary transition-colors hover:bg-accent focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11"
            >
              <span>{tx("打开历史 Schedules 页面", "Open legacy Schedules")}</span>
              <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
            </a>
          </div>
        )}
      </section>
    </div>
  );
}
