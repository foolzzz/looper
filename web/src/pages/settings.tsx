import { useState } from "react";
import { Languages, Search, X } from "lucide-react";
import { EngineSettingsSection } from "@/components/engine-settings";
import { CostGuardSettingsSection } from "@/components/cost-guard-settings";
import { TokenSpendAnalytics } from "@/components/token-spend-analytics";
import { WorkflowsSection } from "@/components/workflows";
import { LlmrecSettingsSection } from "@/components/llmrec-settings";
import { GatewaySettingsSection } from "@/components/gateway-settings";
import { AgentProfilesSection } from "@/components/agent-profiles";
import { ApiClientsSection } from "@/components/api-clients";
import { DevicesSettingsSection } from "@/components/devices-settings";
import { CatalogCard } from "@/components/catalog-card";
import { ChatSettingsSection } from "@/components/chat-settings";
import { IntentRulesSettings } from "@/components/intent-rules-settings";
import { MorningBriefSettingsSection } from "@/components/morning-brief-settings";
import { ProactiveGovernanceCard } from "@/components/proactive-governance-card";
import { ChannelsSection } from "@/components/channel-settings";
import { RoutingSettingsSection } from "@/components/routing-settings";
import { WebhooksSettingsSection } from "@/components/webhooks-settings";
import { ConfigTransferCard } from "@/components/config-transfer";
import { ManagersSection } from "@/components/managers-settings";
import { ModelUsesSection } from "@/components/model-uses";
import { SmartRoutingSettingsSection } from "@/components/smart-routing-settings";
import { ProvidersSection } from "@/components/provider-settings";
import { RolesSection } from "@/components/role-settings";
import { RuntimesSection } from "@/components/runtime-cards";
import { AcpReviewerSettingsSection } from "@/components/acp-reviewer-settings";
import { DshPluginsSection } from "@/components/dsh-plugins";
import { SchedulerSection } from "@/components/scheduler-settings";
import { AutomationsPanel } from "@/components/automations-panel";
import { ContractGatesPanel } from "@/components/contract-gates-panel";
import { MemorySettingsSection } from "@/components/memory-settings";
import { VaultSettingsSection } from "@/components/vault-settings";
import { SecuritySettingsSection } from "@/components/security-settings";
import { ProcessConfinementSettings } from "@/components/process-confinement-settings";
import { OutboundReviewAudit } from "@/components/outbound-review-audit";
import { BrowserSettingsSection } from "@/components/browser-settings";
import { ShortcutSettingsSection } from "@/components/shortcut-settings";
import { useLocale, type Locale } from "@/lib/i18n";
import {
  AGENT_PROFILE,
  DEFAULT_SETTINGS_PAGE,
  SETTINGS_GROUPS,
  SETTINGS_PAGES,
  SIDEBAR_SETTINGS_GROUPS,
  isSettingsPage,
  settingsGroupForPage,
  settingsGroupLabel,
  settingsHref,
  settingsPageDescription,
  settingsPageItem,
  settingsPageLabel,
  type SettingsPageId,
} from "@/lib/settings-pages";
import { cn } from "@/lib/utils";

const LOCALE_OPTIONS: readonly { value: Locale; label: string }[] = [
  { value: "zh", label: "中文 (简体)" },
  { value: "en", label: "English" },
];

/** One Settings page (#settings/<page>[/<sub>]); the sidebar's Settings group lists them. */
export function SettingsPage({ sub }: { sub: string }) {
  const { locale, setLocale, tx } = useLocale();
  const [filterQuery, setFilterQuery] = useState("");
  const [first, ...rest] = sub.split("/");
  const page: SettingsPageId = isSettingsPage(first) ? first : DEFAULT_SETTINGS_PAGE;
  const inner = rest.join("/");
  const activeGroup = settingsGroupForPage(page);
  const trimmedFilter = filterQuery.trim().toLowerCase();
  const filteredPages = trimmedFilter
    ? SETTINGS_PAGES.filter((item) =>
        item.id.toLowerCase().includes(trimmedFilter)
        || item.labelEn.toLowerCase().includes(trimmedFilter)
        || item.labelZh.toLowerCase().includes(trimmedFilter)
        || item.descriptionEn.toLowerCase().includes(trimmedFilter)
        || item.descriptionZh.toLowerCase().includes(trimmedFilter),
      )
    : [];

  return (
    <div className="space-y-6 p-6">
      <header className="space-y-4">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
          <div className="min-w-0">
            <p className="text-xs font-medium text-muted-foreground">
              {tx("设置中心", "Settings")} · {settingsGroupLabel(activeGroup, locale)}
            </p>
            <h1 className="mt-0.5 text-2xl font-bold">{settingsPageLabel(page, locale)}</h1>
            {page !== "roles" && (
              <p className="mt-1 max-w-3xl text-sm text-muted-foreground">
                {settingsPageDescription(page, locale)}
              </p>
            )}
          </div>

          <div
            data-testid="settings-language-switcher"
            className="flex shrink-0 flex-wrap items-center gap-2 self-start rounded-lg border border-border bg-card px-2.5 py-1.5"
          >
            <span className="inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
              <Languages className="h-3.5 w-3.5" aria-hidden="true" />
              {tx("界面语言", "Interface Language")}
            </span>
            <div
              role="group"
              aria-label={tx("界面语言", "Interface Language")}
              className="inline-flex rounded-md border border-border bg-muted/40 p-0.5"
            >
              {LOCALE_OPTIONS.map((option) => {
                const active = locale === option.value;
                return (
                  <button
                    key={option.value}
                    type="button"
                    aria-pressed={active}
                    data-locale-option={option.value}
                    onClick={() => setLocale(option.value)}
                    className={cn(
                      "rounded px-2.5 py-1 text-xs font-medium transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring pointer-coarse:min-h-11 pointer-coarse:px-3",
                      active
                        ? "bg-primary text-primary-foreground"
                        : "text-muted-foreground hover:text-foreground",
                    )}
                  >
                    {option.label}
                  </button>
                );
              })}
            </div>
          </div>
        </div>

        <div className="space-y-2" data-settings-quick-filter="">
          <div className="relative max-w-md">
            <Search
              className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground"
              aria-hidden="true"
            />
            <input
              type="text"
              value={filterQuery}
              onChange={(event) => setFilterQuery(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Escape" && filterQuery.length > 0) {
                  event.preventDefault();
                  setFilterQuery("");
                }
              }}
              placeholder={tx("搜索设置项…", "Filter settings…")}
              aria-label={tx("搜索设置项", "Filter settings")}
              data-settings-filter-input=""
              className="h-8 pointer-coarse:h-11 w-full rounded-md border border-input bg-background pl-8 pr-8 text-xs text-foreground placeholder:text-muted-foreground focus:outline-none focus:ring-2 focus:ring-ring"
            />
            {filterQuery.length > 0 && (
              <button
                type="button"
                onClick={() => setFilterQuery("")}
                aria-label={tx("清除搜索", "Clear filter")}
                data-settings-filter-clear=""
                className="absolute right-1.5 top-1/2 inline-flex h-5 w-5 -translate-y-1/2 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
              >
                <X className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            )}
          </div>
          {trimmedFilter.length > 0 && (
            <div
              role="region"
              aria-label={tx("设置搜索结果", "Matching settings")}
              className="flex flex-wrap items-center gap-1.5 rounded-md border border-border/80 bg-muted/25 p-2"
            >
              {filteredPages.length === 0 ? (
                <p data-settings-filter-empty="" className="text-xs text-muted-foreground">
                  {tx("未找到匹配的设置项。", "No matching settings found.")}
                </p>
              ) : (
                filteredPages.map((item) => {
                  const Icon = item.icon;
                  const group = settingsGroupForPage(item.id);
                  return (
                    <a
                      key={item.id}
                      href={settingsHref(item.id)}
                      data-settings-search-result={item.id}
                      onClick={() => setFilterQuery("")}
                      className={cn(
                        "inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                        item.id === page
                          ? "border-primary/50 bg-primary/10 font-medium text-foreground"
                          : "border-border bg-background text-foreground hover:border-primary/40 hover:bg-accent/60",
                      )}
                    >
                      <Icon className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                      <span>{settingsPageLabel(item, locale)}</span>
                      <span className="text-[11px] text-muted-foreground">
                        · {settingsGroupLabel(group, locale)}
                      </span>
                    </a>
                  );
                })
              )}
            </div>
          )}
        </div>

        <nav
          aria-label={tx("设置分组导航", "Settings sections")}
          className="space-y-2 border-b border-border pb-3"
        >
          <div className="flex flex-wrap items-center gap-1.5">
            {(activeGroup.id === "agents" ? SETTINGS_GROUPS : SIDEBAR_SETTINGS_GROUPS).map((group) => {
              const isCurrentGroup = group.id === activeGroup.id;
              return (
                <a
                  key={group.id}
                  href={settingsHref(group.pages[0])}
                  data-settings-group={group.id}
                  aria-current={isCurrentGroup ? "true" : undefined}
                  className={cn(
                    "inline-flex items-center rounded-md px-2.5 py-1 text-xs font-medium transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring pointer-coarse:min-h-11",
                    isCurrentGroup
                      ? "bg-accent text-foreground"
                      : "text-muted-foreground hover:bg-muted/60 hover:text-foreground",
                  )}
                >
                  {settingsGroupLabel(group, locale)}
                </a>
              );
            })}
          </div>
          <div className="flex flex-wrap items-center gap-1.5">
            {activeGroup.pages.map((pageId) => {
              const item = settingsPageItem(pageId);
              if (!item) return null;
              const Icon = item.icon;
              const isCurrentPage = pageId === page;
              return (
                <a
                  key={pageId}
                  href={settingsHref(pageId)}
                  data-settings-page={pageId}
                  aria-current={isCurrentPage ? "page" : undefined}
                  className={cn(
                    "inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1 text-xs transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring pointer-coarse:min-h-11",
                    isCurrentPage
                      ? "border-primary/50 bg-primary/10 font-medium text-foreground"
                      : "border-transparent text-muted-foreground hover:border-border hover:bg-muted/40 hover:text-foreground",
                  )}
                >
                  <Icon className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                  <span>{settingsPageLabel(item, locale)}</span>
                </a>
              );
            })}
          </div>
        </nav>
        {activeGroup.id === "agents" && (
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border/80 bg-muted/25 px-3 py-2 text-xs text-muted-foreground">
            <span>
              {tx(
                "角色与编排（角色与模型、工作流模板、Bots、技能与 MCP）已整合至「Bots」主页面。",
                "Roles & Workflows (Roles, Workflows, Bots, and Skills & MCP) now live inside the Bots page.",
              )}
            </span>
            <a
              href={
                page === "roles"
                  ? `#employee/roles${inner ? `/${inner}` : ""}`
                  : page === "workflows"
                    ? "#employee/workflows"
                    : page === "catalog"
                      ? "#employee/catalog"
                      : "#employee"
              }
              className="shrink-0 font-medium text-primary underline underline-offset-2"
            >
              {tx("前往 Bots 中心 →", "Open in Bots →")}
            </a>
          </div>
        )}
      </header>

      {page === "providers" && <><EngineSettingsSection /><ProvidersSection adding={inner === "new"} /></>}
      {page === "runtimes" && <><AcpReviewerSettingsSection /><RuntimesSection /><DshPluginsSection /></>}
      {page === AGENT_PROFILE.slug && <AgentProfilesSection />}
      {page === "models" && (
        <div className="space-y-6">
          <ModelUsesSection />
          <SmartRoutingSettingsSection />
        </div>
      )}
      {page === "roles" && <RolesSection sub={inner} />}
      {page === "workflows" && <WorkflowsSection />}
      {page === "managers" && <ManagersSection />}
      {page === "clients" && <ApiClientsSection />}
      {page === "devices" && <DevicesSettingsSection />}
      {page === "catalog" && <CatalogCard />}
      {page === "channels" && <ChannelsSection />}
      {page === "routing" && <RoutingSettingsSection />}
      {page === "webhooks" && <WebhooksSettingsSection />}
      {page === "chat" && (
        <>
          <ProactiveGovernanceCard />
          <ChatSettingsSection />
          <MorningBriefSettingsSection />
          <IntentRulesSettings />
        </>
      )}
      {page === "security" && (inner === "audit" ? <OutboundReviewAudit /> : <>
        <SecuritySettingsSection />
        <ProcessConfinementSettings />
        <ContractGatesPanel />
      </>)}
      {page === "browser" && <BrowserSettingsSection />}
      {page === "cost" && (
        <div className="space-y-6">
          <TokenSpendAnalytics defaultPeriod="7d" />
          <CostGuardSettingsSection />
        </div>
      )}
      {page === "scheduler" && (
        <div className="space-y-6">
          <SchedulerSection />
          <div className="space-y-2">
            <div className="flex justify-end">
              <a
                href="#automations"
                data-settings-open-automations=""
                className="inline-flex items-center gap-1 rounded-sm text-xs font-medium text-primary hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
              >
                {tx("在工作台全宽打开 →", "Open full-width in Work →")}
              </a>
            </div>
            <AutomationsPanel />
          </div>
        </div>
      )}
      {page === "vault" && <><VaultSettingsSection /><MemorySettingsSection /></>}
      {page === "recording" && <LlmrecSettingsSection />}
      {page === "gateway" && <GatewaySettingsSection />}
      {page === "transfer" && <ConfigTransferCard />}
      {page === "shortcuts" && <ShortcutSettingsSection />}
    </div>
  );
}
