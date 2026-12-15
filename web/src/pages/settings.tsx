import { EngineSettingsSection } from "@/components/engine-settings";
import { CostGuardSettingsSection } from "@/components/cost-guard-settings";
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
import { ProvidersSection } from "@/components/provider-settings";
import { RolesSection } from "@/components/role-settings";
import { RuntimesSection } from "@/components/runtime-cards";
import { AcpReviewerSettingsSection } from "@/components/acp-reviewer-settings";
import { DshPluginsSection } from "@/components/dsh-plugins";
import { SchedulerSection } from "@/components/scheduler-settings";
import { MemorySettingsSection } from "@/components/memory-settings";
import { VaultSettingsSection } from "@/components/vault-settings";
import { SecuritySettingsSection } from "@/components/security-settings";
import { ProcessConfinementSettings } from "@/components/process-confinement-settings";
import { OutboundReviewAudit } from "@/components/outbound-review-audit";
import { BrowserSettingsSection } from "@/components/browser-settings";
import { ShortcutSettingsSection } from "@/components/shortcut-settings";
import {
  AGENT_PROFILE,
  DEFAULT_SETTINGS_PAGE,
  isSettingsPage,
  settingsPageLabel,
  type SettingsPageId,
} from "@/lib/settings-pages";

/** What each Settings page is for, under its title; the Roles page writes its own, as it names the roles. */
const DESCRIPTIONS: Record<Exclude<SettingsPageId, "roles">, React.ReactNode> = {
  providers:
    "Where agents' requests go: each provider's protocols, endpoint, sign-in (a runtime's own login, or an API key " +
    "stored masked), model catalog with prices, extra environment and concurrency limit.",
  runtimes:
    "The agent runtimes this version can run, as found on the server's PATH. A runtime's capabilities decide the " +
    "roles it can run. Runtimes are built in; a different binary comes from the server's PATH.",
  [AGENT_PROFILE.slug]: AGENT_PROFILE.help,
  models: "一处查看系统中每一处调用模型的位置、当前生效的 Agent Profile、来源层、兼容约束与其他层覆盖；非派生使用点可直接切换或重置其全局 Profile。",
  workflows: "Reusable task roles, review conditions and execution settings, snapshotted when a task is created.",
  managers:
    "Managers you talk to, each with its own duty, session and spend. Task templates set what a Manager's tasks run with.",
  clients:
    "Tokens for agents and scripts on this machine that use Looper through loopercli. Each token can do everything " +
    "the Manager's tools can; revoke it when it is no longer needed.",
  devices:
    "Pair native iOS/Android devices with 60-second one-time QR codes, manage per-device access scope and revocation, " +
    "and configure direct Apple APNs HTTP/2 push notifications.",
  catalog:
    "Plugins, skills and MCP servers: import, upload, take from git or write them, then install them globally or " +
    "in a project, for the roles that load them.",
  channels:
    "Connect external messaging platforms. Each channel's card says where its credential comes from; saved " +
    "bot connection, credential and allowlist changes take effect after the server restarts. Chat bindings and Only bound chats apply immediately. Channels admit listed senders by default; a Lark chat binding can admit everyone in that chat. Each Manager can have its own bots; a bot's Manager is set when it is added.",
  routing:
    "Deterministic R2 routing rules, interactive dry-run simulator, and global message routing metrics.",
  webhooks:
    "事件驱动入站 Webhooks 网关：通过 HMAC-SHA256 验签、where 过滤、pick 裁剪与 subjectFrom 主题折叠自动投递到管家会话或项目任务。",
  chat: "How the chat with the Manager behaves, on the dashboard and on the channels.",
  security: "对外动作审查、不可信内容围栏与审计。两个开关独立保存，默认关闭。",
  browser: "Managed Chromium (Mode A) feature switches, host allowlists, write policy, login state, and action audit.",
  cost: "真钱、订阅等价花费和在跑运行的预留分开观察。默认关闭；执行模式按金额上限和用量窗口决定是否暂缓。",
  scheduler:
    "System-wide limits of schedules: how close two fires may be, and the run timeout of schedules that follow the default.",
  vault:
    "A local folder of Markdown notes, such as an Obsidian vault, or an obs-srv server holding one. The agents of projects that turn it on read every " +
    "note and write only in its writable folders; each write is a git commit in the vault (obs-srv makes its own).",
  recording: "Capture model requests and responses for analysis. Recording is on by default.",
  gateway: "Let Anthropic clients on this machine use your OpenAI Chat Completions models through local aliases.",
  transfer:
    "One file with the role settings, the providers and Agent Profiles, the catalog with its files and MCP servers, " +
    "global installs, channels, scenario Managers, their task templates, the scheduler's settings and the " +
    "default Manager's persona.",
  shortcuts:
    "Customize Workbench keyboard shortcuts locally in this browser, detect binding conflicts, and restore defaults.",
};

/** One Settings page (#settings/<page>[/<sub>]); the sidebar's Settings group lists them. */
export function SettingsPage({ sub }: { sub: string }) {
  const [first, ...rest] = sub.split("/");
  const page: SettingsPageId = isSettingsPage(first) ? first : DEFAULT_SETTINGS_PAGE;
  const inner = rest.join("/");

  return (
    <div className="space-y-6 p-6">
      <div>
        <h1 className="text-2xl font-bold">{settingsPageLabel(page)}</h1>
        {page !== "roles" && <p className="mt-1 max-w-3xl text-sm text-muted-foreground">{DESCRIPTIONS[page]}</p>}
      </div>
      {page === "providers" && <><EngineSettingsSection /><ProvidersSection adding={inner === "new"} /></>}
      {page === "runtimes" && <><AcpReviewerSettingsSection /><RuntimesSection /><DshPluginsSection /></>}
      {page === AGENT_PROFILE.slug && <AgentProfilesSection />}
      {page === "models" && <ModelUsesSection />}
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
      </>)}
      {page === "browser" && <BrowserSettingsSection />}
      {page === "cost" && <CostGuardSettingsSection />}
      {page === "scheduler" && <SchedulerSection />}
      {page === "vault" && <><VaultSettingsSection /><MemorySettingsSection /></>}
      {page === "recording" && <LlmrecSettingsSection />}
      {page === "gateway" && <GatewaySettingsSection />}
      {page === "transfer" && <ConfigTransferCard />}
      {page === "shortcuts" && <ShortcutSettingsSection />}
    </div>
  );
}
