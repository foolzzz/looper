import { useEffect, useMemo, useState } from "react";
import {
  Bot,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  GitBranch,
  GitMerge,
  Plus,
  Puzzle,
  Search,
  ShieldCheck,
  Sparkles,
  Users,
  Workflow,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import type { ManagerInfo } from "@/lib/api";
import { useWorkLocale } from "@/lib/i18n";
import { formatUsd } from "@/lib/usage";
import { cn } from "@/lib/utils";
import {
  DEFAULT_DIGITAL_EMPLOYEE_NAME,
  digitalEmployeeDisplayName,
} from "@/components/work-agent-sessions";

const COLLAPSE_STORAGE_KEY = "looper.employee.roster_collapsed";

export type OrchestrationTabId = "roles" | "workflows" | "catalog" | "governance" | "intents";

export const ORCHESTRATION_ITEMS: ReadonlyArray<{
  id: OrchestrationTabId;
  zh: string;
  en: string;
  icon: React.ElementType;
}> = [
  { id: "roles", zh: "角色与模型", en: "Roles", icon: Users },
  { id: "workflows", zh: "工作流模板", en: "Workflows", icon: Workflow },
  { id: "catalog", zh: "技能与 MCP", en: "Skills & MCP", icon: Puzzle },
  { id: "governance", zh: "主动治理与降噪", en: "Governance & Noise", icon: ShieldCheck },
  { id: "intents", zh: "意图规则", en: "Intent Rules", icon: GitBranch },
];

export function formatEmployeeDisplayName(
  item: Pick<ManagerInfo, "id" | "name">,
  locale: "zh" | "en",
): string {
  const normalized =
    item.id === "manager" ? digitalEmployeeDisplayName(item.name) : item.name.trim() || item.id;
  if (locale === "en" && normalized === DEFAULT_DIGITAL_EMPLOYEE_NAME) {
    return "Digital Employee";
  }
  return normalized;
}

function statusDotClass(manager: ManagerInfo): string {
  if (manager.state?.sync === "pending") return "bg-warning";
  if (!manager.enabled) return "bg-muted-foreground/40";
  if (manager.state?.running) return "bg-success";
  return "bg-primary";
}

function initialsOf(label: string): string {
  const clean = label.trim();
  if (!clean) return "DE";
  return clean.slice(0, 2).toUpperCase();
}

export function DigitalEmployeeRosterPane({
  managers,
  selectedId,
  activeOrchestrationTab = null,
  pendingProposalsById,
  creatingNew,
  consolidating,
  onSelect,
  onSelectOrchestration,
  onToggleCreate,
  onToggleConsolidate,
}: {
  managers: ManagerInfo[];
  selectedId: string;
  activeOrchestrationTab?: OrchestrationTabId | null;
  pendingProposalsById?: Record<string, number>;
  creatingNew: boolean;
  consolidating: boolean;
  onSelect: (managerId: string) => void;
  onSelectOrchestration: (tab: OrchestrationTabId) => void;
  onToggleCreate: () => void;
  onToggleConsolidate: () => void;
}) {
  const { locale, tx } = useWorkLocale();
  const [query, setQuery] = useState("");
  const [collapsed, setCollapsed] = useState<boolean>(() => {
    try {
      return window.localStorage.getItem(COLLAPSE_STORAGE_KEY) === "1";
    } catch {
      return false;
    }
  });
  const [mobileOpen, setMobileOpen] = useState(false);

  useEffect(() => {
    try {
      window.localStorage.setItem(COLLAPSE_STORAGE_KEY, collapsed ? "1" : "0");
    } catch {
      // ignore storage failure
    }
  }, [collapsed]);

  const hasScenarios = useMemo(() => managers.some((m) => !m.builtin), [managers]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return managers;
    return managers.filter((m) => {
      const label = formatEmployeeDisplayName(m, locale).toLowerCase();
      const aliases = (m.routing_aliases ?? []).join(" ").toLowerCase();
      return (
        label.includes(q) ||
        m.id.toLowerCase().includes(q) ||
        (m.description ?? "").toLowerCase().includes(q) ||
        aliases.includes(q)
      );
    });
  }, [managers, query, locale]);

  const selectedManager = managers.find((m) => m.id === selectedId) ?? managers[0];
  const selectedLabel = activeOrchestrationTab
    ? (() => {
        const found = ORCHESTRATION_ITEMS.find((i) => i.id === activeOrchestrationTab);
        return found ? tx(found.zh, found.en) : tx("角色与编排", "Roles & Workflows");
      })()
    : selectedManager
      ? formatEmployeeDisplayName(selectedManager, locale)
      : tx(DEFAULT_DIGITAL_EMPLOYEE_NAME, "Digital Employee");

  const handleSelect = (id: string) => {
    onSelect(id);
    setMobileOpen(false);
  };

  const handleSelectOrchestration = (tab: OrchestrationTabId) => {
    onSelectOrchestration(tab);
    setMobileOpen(false);
  };

  const renderRosterItems = (compact: boolean, scrollable: boolean) => (
    <div
      role="listbox"
      aria-label={tx("数字员工列表", "Digital Employees")}
      className={cn(
        "space-y-1 p-2",
        scrollable && "min-h-0 flex-1 overflow-y-auto overscroll-contain",
      )}
    >
      {filtered.length === 0 ? (
        <div className="rounded-md border border-dashed border-border px-3 py-6 text-center text-xs text-muted-foreground">
          {tx("没有匹配的数字员工", "No matching digital employees")}
        </div>
      ) : (
        filtered.map((m) => {
          const active =
            m.id === selectedId && !creatingNew && !consolidating && activeOrchestrationTab === null;
          const displayName = formatEmployeeDisplayName(m, locale);
          const pendingCount = pendingProposalsById?.[m.id] ?? 0;
          const aliases = m.routing_aliases ?? [];
          const allTools = m.builtin || m.tools === "all";

          if (compact) {
            const titleText =
              pendingCount > 0
                ? `${displayName} (${m.id}) · ${tx(`${pendingCount} 条待审提案`, `${pendingCount} pending`)}`
                : `${displayName} (${m.id})`;
            return (
              <button
                key={m.id}
                type="button"
                role="option"
                aria-selected={active}
                data-employee-roster-item={m.id}
                title={titleText}
                onClick={() => handleSelect(m.id)}
                className={cn(
                  "relative flex h-10 w-10 items-center justify-center rounded-lg border text-xs font-semibold transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                  active
                    ? "border-primary/40 bg-primary/15 text-foreground"
                    : "border-transparent bg-transparent text-muted-foreground hover:bg-muted/70 hover:text-foreground",
                )}
              >
                {m.builtin ? (
                  <Sparkles className="h-4 w-4 text-primary" aria-hidden="true" />
                ) : (
                  <span>{initialsOf(displayName)}</span>
                )}
                {pendingCount > 0 && (
                  <span
                    aria-hidden="true"
                    className="absolute right-0.5 top-0.5 h-2 w-2 rounded-full bg-warning ring-2 ring-background"
                  />
                )}
                <span
                  aria-hidden="true"
                  className={cn(
                    "absolute bottom-1 right-1 h-2 w-2 rounded-full ring-2 ring-background",
                    statusDotClass(m),
                  )}
                />
              </button>
            );
          }

          return (
            <button
              key={m.id}
              type="button"
              role="option"
              aria-selected={active}
              data-employee-roster-item={m.id}
              onClick={() => handleSelect(m.id)}
              className={cn(
                "group flex w-full flex-col gap-1.5 rounded-lg border px-2.5 py-2 pointer-coarse:min-h-11 text-left transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                active
                  ? "border-primary/35 bg-primary/10 text-foreground shadow-sm"
                  : "border-transparent bg-transparent text-foreground hover:border-border/70 hover:bg-muted/60",
              )}
            >
              <div className="flex items-center justify-between gap-1.5">
                <div className="flex min-w-0 items-center gap-2">
                  <span
                    aria-hidden="true"
                    className={cn("h-2 w-2 shrink-0 rounded-full", statusDotClass(m))}
                  />
                  <span className="truncate text-xs font-semibold leading-tight">
                    {displayName}
                  </span>
                </div>
                <div className="flex shrink-0 items-center gap-1">
                  {pendingCount > 0 && (
                    <Badge
                      variant="warning"
                      className="h-4 min-w-4 justify-center px-1 py-0 text-[10px] leading-none tabular-nums"
                    >
                      {pendingCount > 99 ? "99+" : pendingCount}
                    </Badge>
                  )}
                  {m.builtin ? (
                    <Badge variant="default" className="h-4 px-1.5 py-0 text-[10px] leading-none">
                      {tx("主员工", "Default")}
                    </Badge>
                  ) : !m.enabled ? (
                    <Badge variant="outline" className="h-4 px-1.5 py-0 text-[10px] leading-none">
                      {tx("已停用", "Off")}
                    </Badge>
                  ) : null}
                </div>
              </div>

              <div className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 pl-4 text-[11px] text-muted-foreground">
                <span className="truncate font-mono text-[10px]">{m.id}</span>
                <span aria-hidden="true">·</span>
                <span>{allTools ? tx("全工具", "All tools") : tx("任务工具", "Tasks")}</span>
                {m.profile_name && (
                  <>
                    <span aria-hidden="true">·</span>
                    <span className="truncate max-w-[7rem]">{m.profile_name}</span>
                  </>
                )}
              </div>

              {(aliases.length > 0 || (m.spend?.today_usd ?? 0) > 0 || m.state?.sync === "pending") && (
                <div className="flex flex-wrap items-center gap-1 pl-4">
                  {aliases.slice(0, 2).map((alias) => (
                    <span
                      key={alias}
                      className="rounded bg-muted px-1 py-0.5 font-mono text-[10px] text-muted-foreground"
                    >
                      #{alias}
                    </span>
                  ))}
                  {aliases.length > 2 && (
                    <span className="text-[10px] text-muted-foreground">+{aliases.length - 2}</span>
                  )}
                  {(m.spend?.today_usd ?? 0) > 0 && (
                    <span className="ml-auto font-mono text-[10px] text-muted-foreground">
                      {formatUsd(m.spend.today_usd)}
                    </span>
                  )}
                  {m.state?.sync === "pending" && (
                    <Badge variant="warning" className="h-4 px-1 py-0 text-[10px] leading-none">
                      {tx("同步中", "Syncing")}
                    </Badge>
                  )}
                </div>
              )}
            </button>
          );
        })
      )}
    </div>
  );

  const renderOrchestrationNav = (compact: boolean) => (
    <div
      data-employee-orchestration-nav=""
      className="shrink-0 border-t border-border/70 p-2"
    >
      {!compact && (
        <div className="mb-1 flex items-center justify-between px-2 py-0.5">
          <span className="text-[11px] font-semibold tracking-tight text-muted-foreground">
            {tx("角色与编排", "Roles & Workflows")}
          </span>
          <Badge variant="outline" className="h-4 px-1 py-0 text-[9px] leading-none">
            {tx("全局", "Global")}
          </Badge>
        </div>
      )}
      <div className={cn("space-y-0.5", compact && "flex flex-col items-center")}>
        {ORCHESTRATION_ITEMS.map(({ id, zh, en, icon: Icon }) => {
          const active = activeOrchestrationTab === id && !creatingNew && !consolidating;
          const label = tx(zh, en);
          if (compact) {
            return (
              <button
                key={id}
                type="button"
                data-roster-orchestration={id}
                aria-current={active ? "page" : undefined}
                title={label}
                aria-label={label}
                onClick={() => handleSelectOrchestration(id)}
                className={cn(
                  "flex h-9 w-9 items-center justify-center rounded-lg transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                  active
                    ? "bg-primary/15 text-primary"
                    : "text-muted-foreground hover:bg-muted/70 hover:text-foreground",
                )}
              >
                <Icon className="h-4 w-4" aria-hidden="true" />
              </button>
            );
          }
          return (
            <button
              key={id}
              type="button"
              data-roster-orchestration={id}
              aria-current={active ? "page" : undefined}
              onClick={() => handleSelectOrchestration(id)}
              className={cn(
                "flex w-full items-center gap-2 rounded-md px-2.5 py-1.5 pointer-coarse:min-h-11 text-left text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                active
                  ? "bg-primary/10 text-primary"
                  : "text-muted-foreground hover:bg-muted/60 hover:text-foreground",
              )}
            >
              <Icon className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              <span className="truncate">{label}</span>
            </button>
          );
        })}
      </div>
    </div>
  );

  return (
    <>
      {/* Narrow mobile selector bar + single-scroll expandable drawer */}
      <div className="border-b border-border bg-card/40 px-3 py-2 md:hidden">
        <div className="flex items-center justify-between gap-2">
          <button
            type="button"
            onClick={() => setMobileOpen((v) => !v)}
            aria-expanded={mobileOpen}
            className="flex min-w-0 flex-1 items-center justify-between gap-2 rounded-lg border border-border bg-background px-2.5 py-2 pointer-coarse:min-h-11 text-left text-xs font-medium text-foreground"
          >
            <span className="flex min-w-0 items-center gap-2">
              <Bot className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
              <span className="truncate">{selectedLabel}</span>
              <Badge variant="outline" className="h-4 px-1.5 text-[10px] tabular-nums">
                {managers.length}
              </Badge>
            </span>
            <ChevronDown
              className={cn("h-3.5 w-3.5 shrink-0 text-muted-foreground transition-transform", mobileOpen && "rotate-180")}
              aria-hidden="true"
            />
          </button>
          {hasScenarios && (
            <Button
              type="button"
              size="sm"
              variant={consolidating ? "default" : "outline"}
              onClick={() => {
                setMobileOpen(false);
                onToggleConsolidate();
              }}
              aria-label={tx("归并场景员工", "Consolidate scenario employees")}
              className="h-9 w-9 pointer-coarse:h-11 pointer-coarse:w-11 shrink-0 p-0"
            >
              <GitMerge className="h-3.5 w-3.5" aria-hidden="true" />
            </Button>
          )}
          <Button
            type="button"
            size="sm"
            variant={creatingNew ? "default" : "outline"}
            onClick={() => {
              setMobileOpen(false);
              onToggleCreate();
            }}
            aria-label={tx("新建数字员工", "New Digital Employee")}
            className="h-9 w-9 pointer-coarse:h-11 pointer-coarse:w-11 shrink-0 p-0"
          >
            <Plus className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
        </div>
        {mobileOpen && (
          <div className="mt-2 max-h-80 overflow-y-auto overscroll-contain rounded-lg border border-border bg-background">
            {managers.length >= 3 && (
              <div className="border-b border-border p-2">
                <Input
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  placeholder={tx("筛选名称、ID 或 #别名…", "Filter by name, ID or #alias…")}
                  className="h-8 text-xs"
                />
              </div>
            )}
            {renderRosterItems(false, false)}
            {renderOrchestrationNav(false)}
          </div>
        )}
      </div>

      {/* Desktop persistent left master pane */}
      <aside
        data-employee-roster=""
        data-collapsed={collapsed ? "true" : "false"}
        aria-label={tx("数字员工目录", "Digital Employee Directory")}
        className={cn(
          "hidden shrink-0 flex-col border-r border-border bg-card/30 transition-[width] duration-150 md:flex",
          collapsed ? "w-14" : "w-64 lg:w-72",
        )}
      >
        {/* Roster Header */}
        <div
          className={cn(
            "flex h-11 shrink-0 items-center border-b border-border/70 px-2.5",
            collapsed ? "justify-center" : "justify-between gap-1.5",
          )}
        >
          {!collapsed && (
            <div className="flex min-w-0 items-center gap-1.5">
              <Bot className="h-4 w-4 shrink-0 text-primary" aria-hidden="true" />
              <span className="truncate text-xs font-semibold tracking-tight text-foreground">
                {tx("数字员工", "Digital Employees")}
              </span>
              <Badge variant="outline" className="h-4 px-1.5 font-mono text-[10px] leading-none tabular-nums">
                {managers.length}
              </Badge>
            </div>
          )}

          <div className="flex shrink-0 items-center gap-1">
            {!collapsed && (
              <>
                <Button
                  type="button"
                  size="sm"
                  variant={creatingNew ? "default" : "ghost"}
                  data-employee-create-btn=""
                  aria-label={tx("新建数字员工", "New Digital Employee")}
                  title={tx("新建数字员工", "New Digital Employee")}
                  onClick={onToggleCreate}
                  className="h-7 w-7 p-0"
                >
                  <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                </Button>
                {hasScenarios && (
                  <Button
                    type="button"
                    size="sm"
                    variant={consolidating ? "outline" : "ghost"}
                    data-employee-consolidate-btn=""
                    aria-label={tx("归并场景员工", "Consolidate scenario employees")}
                    title={tx("归并场景员工至主员工", "Consolidate scenario employees")}
                    onClick={onToggleConsolidate}
                    className="h-7 w-7 p-0"
                  >
                    <GitMerge className="h-3.5 w-3.5" aria-hidden="true" />
                  </Button>
                )}
              </>
            )}
            <Button
              type="button"
              size="sm"
              variant="ghost"
              data-employee-roster-collapse=""
              aria-label={collapsed ? tx("展开员工列表", "Expand roster") : tx("收起员工列表", "Collapse roster")}
              title={collapsed ? tx("展开员工列表", "Expand roster") : tx("收起员工列表", "Collapse roster")}
              onClick={() => setCollapsed((v) => !v)}
              className="h-7 w-7 p-0 text-muted-foreground"
            >
              {collapsed ? (
                <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />
              ) : (
                <ChevronLeft className="h-3.5 w-3.5" aria-hidden="true" />
              )}
            </Button>
          </div>
        </div>

        {/* Search box */}
        {!collapsed && (
          <div className="shrink-0 border-b border-border/50 p-2">
            <div className="relative">
              <Search
                className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground"
                aria-hidden="true"
              />
              <Input
                data-employee-roster-search=""
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder={tx("筛选名称、ID 或 #别名…", "Filter by name, ID or #alias…")}
                aria-label={tx("筛选数字员工", "Filter digital employees")}
                className="h-7 pl-8 pr-7 text-xs"
              />
              {query && (
                <button
                  type="button"
                  onClick={() => setQuery("")}
                  aria-label={tx("清空筛选", "Clear filter")}
                  className="absolute right-1.5 top-1/2 -translate-y-1/2 rounded p-0.5 text-muted-foreground hover:text-foreground"
                >
                  <X className="h-3 w-3" aria-hidden="true" />
                </button>
              )}
            </div>
          </div>
        )}

        {/* Roster list */}
        {renderRosterItems(collapsed, true)}

        {/* Roles & Orchestration Global Section */}
        {renderOrchestrationNav(collapsed)}

        {/* Collapsed create button at bottom */}
        {collapsed && (
          <div className="flex shrink-0 flex-col items-center gap-1 border-t border-border/60 p-2">
            <Button
              type="button"
              size="sm"
              variant={creatingNew ? "default" : "ghost"}
              aria-label={tx("新建数字员工", "New Digital Employee")}
              title={tx("新建数字员工", "New Digital Employee")}
              onClick={onToggleCreate}
              className="h-8 w-8 p-0"
            >
              <Plus className="h-4 w-4" aria-hidden="true" />
            </Button>
          </div>
        )}
      </aside>
    </>
  );
}
