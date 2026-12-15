import { useState, type ReactNode } from "react";
import { ChevronDown, ChevronRight } from "lucide-react";
import { cn } from "@/lib/utils";

const SECTION_STORAGE_PREFIX = "looper.work.section.";

function readStoredOpen(id: string): boolean | null {
  try {
    const raw = window.localStorage.getItem(`${SECTION_STORAGE_PREFIX}${id}`);
    if (raw === "true") return true;
    if (raw === "false") return false;
    return null;
  } catch {
    return null;
  }
}

function writeStoredOpen(id: string, open: boolean): void {
  try {
    window.localStorage.setItem(`${SECTION_STORAGE_PREFIX}${id}`, open ? "true" : "false");
  } catch {
    // Storage failures leave the section toggleable for the current session.
  }
}

export interface WorkCollapsibleSectionProps {
  /** Persisted under `looper.work.section.<id>`. */
  id: string;
  title: string;
  /** Quiet count displayed right next to the title. */
  count?: number | string | null;
  /** Quiet 1-line summary pill displayed on the right side of the header button. */
  summary?: string | null;
  /** Optional right-aligned icon action buttons (rendered outside the toggle button). */
  actions?: ReactNode;
  /** Default expanded state when no preference is persisted yet. */
  defaultOpen?: boolean;
  /** Keeps the section open when active selection lives inside it. */
  forceOpen?: boolean;
  /** Semantic section aria-label (defaults to `title`). */
  ariaLabel?: string;
  ariaBusy?: boolean;
  className?: string;
  headerClassName?: string;
  bodyClassName?: string;
  children: ReactNode;
}

export function WorkCollapsibleSection({
  id,
  title,
  count,
  summary,
  actions,
  defaultOpen = true,
  forceOpen = false,
  ariaLabel,
  ariaBusy,
  className,
  headerClassName,
  bodyClassName,
  children,
}: WorkCollapsibleSectionProps) {
  const [storedPref, setStoredPref] = useState<boolean | null>(() => readStoredOpen(id));
  const isOpen = forceOpen ? true : (storedPref !== null ? storedPref : defaultOpen);
  const bodyId = `work-section-body-${id}`;

  const toggle = () => {
    const next = !isOpen;
    setStoredPref(next);
    writeStoredOpen(id, next);
  };

  return (
    <section
      aria-label={ariaLabel ?? title}
      aria-busy={ariaBusy}
      data-work-section={id}
      data-open={isOpen ? "true" : "false"}
      className={cn("border-b border-border/60 last:border-b-0", className)}
    >
      <div className={cn("flex items-center gap-1 px-2.5 py-1.5", headerClassName)}>
        <button
          type="button"
          onClick={toggle}
          aria-expanded={isOpen}
          aria-controls={bodyId}
          className="flex min-w-0 flex-1 items-center gap-1.5 rounded-md px-1 py-0.5 pointer-coarse:min-h-11 text-left text-[11.5px] font-semibold tracking-tight text-muted-foreground transition-colors hover:bg-accent/60 hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
        >
          {isOpen ? (
            <ChevronDown className="h-3.5 w-3.5 shrink-0 opacity-75" aria-hidden="true" />
          ) : (
            <ChevronRight className="h-3.5 w-3.5 shrink-0 opacity-75" aria-hidden="true" />
          )}
          <span className="truncate">{title}</span>
          {count !== undefined && count !== null && count !== "" && (
            <span className="shrink-0 rounded bg-muted/70 px-1.5 py-0 text-[10.5px] font-medium tabular-nums text-muted-foreground">
              {count}
            </span>
          )}
          {summary && (
            <span
              title={summary}
              className="ml-auto max-w-[9.5rem] shrink-0 truncate rounded-full bg-muted/70 px-1.5 py-0.5 text-[10px] font-normal text-muted-foreground"
            >
              {summary}
            </span>
          )}
        </button>
        {actions && (
          <div className="flex shrink-0 items-center gap-0.5">
            {actions}
          </div>
        )}
      </div>
      {isOpen && (
        <div id={bodyId} className={cn(bodyClassName)}>
          {children}
        </div>
      )}
    </section>
  );
}
