import { useState } from "react";
import { ArrowRight, Info, X } from "lucide-react";
import { useLocale } from "@/lib/i18n";

export type LegacyViewId = "gates" | "schedules" | "ledger";

export function legacyBannerStorageKey(view: LegacyViewId): string {
  return `looper.n4.legacy_banner_dismissed.${view}`;
}

function readDismissed(view: LegacyViewId): boolean {
  try {
    return window.localStorage.getItem(legacyBannerStorageKey(view)) === "true";
  } catch {
    return false;
  }
}

function persistDismissed(view: LegacyViewId): void {
  try {
    window.localStorage.setItem(legacyBannerStorageKey(view), "true");
  } catch {
    // Private mode or disabled storage still allows dismissing for the current session.
  }
}

export interface LegacyViewBannerProps {
  view: LegacyViewId;
  targetHref: string;
  titleZh: string;
  titleEn: string;
  actionZh: string;
  actionEn: string;
  onNavigate?: (href: string) => void;
}

/**
 * Dismissible, low-noise migration banner for legacy views (#gates, #schedules, #ledger).
 * Persists dismissal in localStorage under `looper.n4.legacy_banner_dismissed.<view>`.
 */
export function LegacyViewBanner({
  view,
  targetHref,
  titleZh,
  titleEn,
  actionZh,
  actionEn,
  onNavigate,
}: LegacyViewBannerProps) {
  const { tx } = useLocale();
  const [dismissed, setDismissed] = useState(() => readDismissed(view));

  if (dismissed) return null;

  const dismiss = () => {
    setDismissed(true);
    persistDismissed(view);
  };

  return (
    <aside
      data-legacy-view-banner={view}
      aria-label={tx("视图迁移提示", "View migration notice")}
      className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border bg-muted/40 px-3.5 py-2 text-xs text-muted-foreground"
    >
      <div className="flex min-w-0 flex-1 items-center gap-2">
        <Info className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
        <span className="min-w-0 break-words text-foreground/90">{tx(titleZh, titleEn)}</span>
      </div>
      <div className="flex shrink-0 items-center gap-2">
        <a
          href={targetHref}
          onClick={(event) => {
            if (onNavigate) {
              event.preventDefault();
              onNavigate(targetHref);
            }
          }}
          className="inline-flex min-h-7 items-center gap-1 rounded-md px-2 py-1 font-medium text-primary transition-colors hover:bg-accent hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11"
        >
          <span>{tx(actionZh, actionEn)}</span>
          <ArrowRight className="h-3 w-3 shrink-0" aria-hidden="true" />
        </a>
        <button
          type="button"
          data-legacy-banner-dismiss={view}
          onClick={dismiss}
          aria-label={tx("关闭提示", "Dismiss notice")}
          title={tx("不再提示", "Dismiss")}
          className="inline-flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:h-11 pointer-coarse:w-11"
        >
          <X className="h-3.5 w-3.5" aria-hidden="true" />
        </button>
      </div>
    </aside>
  );
}
