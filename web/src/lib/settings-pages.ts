import {
  ArrowLeftRight,
  Bot,
  CalendarClock,
  Cloud,
  Cpu,
  GitBranch,
  Globe,
  Keyboard,
  KeyRound,
  Layers,
  Library,
  MessageCircle,
  MessageSquare,
  Puzzle,
  Shield,
  Smartphone,
  UserCog,
  Users,
  Webhook,
  type LucideIcon,
} from "lucide-react";
import { resolveLocale, type Locale } from "@/lib/i18n";

/**
 * An Agent Profile: a row of `agent_profiles` (the API's `/api/v1/profiles/*`), a runtime, an LLM provider and a
 * model with an effort. Its name, plural, route and help text live here only.
 */
export const AGENT_PROFILE = {
  name: "Agent Profile",
  nameZh: "Agent 配置方案",
  plural: "Agent Profiles",
  pluralZh: "Agent 配置方案",
  slug: "profiles",
  help: "A runtime, an LLM provider and a model, with an effort. Roles, projects and tasks select one.",
  helpZh: "由运行时、LLM 供应商、模型与推理强度（effort）组成的配置方案，供各角色、项目与任务选用。",
} as const;

export interface SettingsPageMeta {
  id: string;
  label: string;
  labelEn: string;
  labelZh: string;
  descriptionEn: string;
  descriptionZh: string;
  icon: LucideIcon;
}

/** The Settings pages, in the order the sidebar lists them; each is #settings/<id>. */
export const SETTINGS_PAGES = [
  {
    id: "providers",
    label: "LLM Providers",
    labelEn: "LLM Providers",
    labelZh: "供应商与账号",
    descriptionEn:
      "Where agents' requests go: each provider's protocols, endpoint, sign-in (a runtime's own login, or an API key " +
      "stored masked), model catalog with prices, extra environment and concurrency limit.",
    descriptionZh:
      "决定 Agent 请求发往何处：配置各供应商的协议、端点、登录态（运行时自身登录或脱敏保存的 API Key）、带价格的模型目录、额外环境变量与并发上限，以及引擎失败处理策略。",
    icon: Cloud,
  },
  {
    id: "runtimes",
    label: "Agent Runtimes",
    labelEn: "Agent Runtimes",
    labelZh: "Agent 运行时",
    descriptionEn:
      "The agent runtimes this version can run, as found on the server's PATH. A runtime's capabilities decide the " +
      "roles it can run. Runtimes are built in; a different binary comes from the server's PATH.",
    descriptionZh:
      "当前版本可执行的内置 Agent 运行时（自动从服务端 PATH 探测）。运行时的能力决定它可承担的角色；如需更换二进制文件，请调整服务端 PATH。",
    icon: Cpu,
  },
  {
    id: AGENT_PROFILE.slug,
    label: AGENT_PROFILE.plural,
    labelEn: AGENT_PROFILE.plural,
    labelZh: AGENT_PROFILE.pluralZh,
    descriptionEn: AGENT_PROFILE.help,
    descriptionZh: AGENT_PROFILE.helpZh,
    icon: Bot,
  },
  {
    id: "models",
    label: "模型使用",
    labelEn: "Model Usage",
    labelZh: "模型使用",
    descriptionEn:
      "View every model call site across the system, its active Agent Profile, source layer, compatibility constraints, " +
      "and overrides; switch or reset global profiles for non-derived call sites directly.",
    descriptionZh:
      "一处查看系统中每一处调用模型的位置、当前生效的 Agent Profile、来源层、兼容约束与其他层覆盖；非派生使用点可直接切换或重置其全局 Profile。",
    icon: Layers,
  },
  {
    id: "roles",
    label: "Roles",
    labelEn: "Roles",
    labelZh: "角色与模型",
    descriptionEn: "Shared defaults and per-role overrides for Manager, Planner, Worker, and Reviewer.",
    descriptionZh: "管理管家、规划者、执行者与评审者的共享默认配置及按角色覆盖项。",
    icon: Users,
  },
  {
    id: "workflows",
    label: "Workflows",
    labelEn: "Workflows",
    labelZh: "工作流模板",
    descriptionEn: "Reusable task roles, review conditions and execution settings, snapshotted when a task is created.",
    descriptionZh: "可复用的任务角色、评审条件与执行配置，在创建任务时生成快照。",
    icon: Users,
  },
  {
    id: "managers",
    label: "Managers",
    labelEn: "Managers",
    labelZh: "场景管家",
    descriptionEn:
      "Managers you talk to, each with its own duty, session and spend. Task templates set what a Manager's tasks run with.",
    descriptionZh:
      "与你对话的各位管家，各自拥有独立职责、会话与花费统计；任务模板决定该管家所建任务的默认运行配置。",
    icon: UserCog,
  },
  {
    id: "clients",
    label: "API clients",
    labelEn: "API clients",
    labelZh: "API 客户端",
    descriptionEn:
      "Tokens for agents and scripts on this machine that use Looper through loopercli. Each token can do everything " +
      "the Manager's tools can; revoke it when it is no longer needed.",
    descriptionZh:
      "为本机通过 loopercli 调用 Looper 的 Agent 与脚本签发访问令牌。每个令牌拥有与管家工具同等的权限，不再使用时请及时吊销。",
    icon: KeyRound,
  },
  {
    id: "devices",
    label: "Mobile Devices",
    labelEn: "Mobile Devices",
    labelZh: "移动设备",
    descriptionEn:
      "Pair native iOS/Android devices with 60-second one-time QR codes, obtain iOS device UDIDs via /ios/udid Safari profile or macOS USB detection for Apple Developer registration, manage per-device access scope and revocation, " +
      "and configure direct Apple APNs HTTP/2 push notifications.",
    descriptionZh:
      "使用 60 秒一次性二维码配对原生 iOS/Android 设备，内置 iOS UDID 获取帮助页（/ios/udid 描述文件扫码或 Mac USB 一键读取，用于 Apple 开发者注册测试真机），管理单设备访问范围与吊销，并配置 Apple APNs HTTP/2 推送通知。",
    icon: Smartphone,
  },
  {
    id: "catalog",
    label: "Skills & MCP",
    labelEn: "Skills & MCP",
    labelZh: "技能与 MCP",
    descriptionEn:
      "Plugins, skills and MCP servers: import, upload, take from git or write them, then install them globally or " +
      "in a project, for the roles that load them.",
    descriptionZh:
      "插件、Skill 与 MCP 服务目录：支持从本机导入、上传、Git 拉取或在线编写，并按全局或项目维度安装给指定角色。",
    icon: Puzzle,
  },
  {
    id: "channels",
    label: "Channels",
    labelEn: "Channels",
    labelZh: "外部渠道",
    descriptionEn:
      "Connect external messaging platforms. Each channel's card says where its credential comes from; saved " +
      "connector, credential and allowlist changes take effect after the server restarts. Chat bindings and Only bound chats apply immediately. Channels admit listed senders by default; a Lark chat binding can admit everyone in that chat. Each Bot can have its own connectors; a connector's Bot is set when it is added.",
    descriptionZh:
      "接入外部消息平台。各渠道卡片会标明凭据来源；连接器配置、凭据与白名单改动在服务重启后生效，会话绑定与「仅绑定会话」立即生效。默认仅准入白名单发送者，飞书会话绑定可放行群内全员；每个 Bot 均可配置独立连接器。",
    icon: MessageCircle,
  },
  {
    id: "routing",
    label: "Routing",
    labelEn: "Routing",
    labelZh: "消息路由",
    descriptionEn:
      "Deterministic R2 routing rules, interactive dry-run simulator, and global message routing metrics.",
    descriptionZh: "确定性 R2 消息路由规则、交互式演练模拟器以及全局消息路由指标。",
    icon: GitBranch,
  },
  {
    id: "webhooks",
    label: "Webhooks",
    labelEn: "Webhooks",
    labelZh: "入站 Webhooks",
    descriptionEn:
      "Event-driven inbound Webhooks gateway: verifies HMAC-SHA256 signatures, filters with where, trims payloads with " +
      "pick, and folds topics with subjectFrom to deliver into Manager sessions or project tasks.",
    descriptionZh:
      "事件驱动入站 Webhooks 网关：通过 HMAC-SHA256 验签、where 过滤、pick 裁剪与 subjectFrom 主题折叠自动投递到管家会话或项目任务。",
    icon: Webhook,
  },
  {
    id: "chat",
    label: "Chat",
    labelEn: "Chat",
    labelZh: "对话与管家",
    descriptionEn: "How the chat with the Manager behaves, on the dashboard and on the channels.",
    descriptionZh: "配置在控制台与外部渠道中和管家对话的行为、上下文、人格与通知策略。",
    icon: MessageSquare,
  },
  {
    id: "security",
    label: "安全",
    labelEn: "Security",
    labelZh: "安全与围栏",
    descriptionEn:
      "Outbound action review, untrusted content fencing, and audit logs. Both switches save independently and are off by default.",
    descriptionZh: "对外动作审查、不可信内容围栏与审计。两个开关独立保存，默认关闭。",
    icon: Shield,
  },
  {
    id: "browser",
    label: "Browser",
    labelEn: "Browser",
    labelZh: "托管浏览器",
    descriptionEn:
      "Managed Chromium (Mode A) feature switches, host allowlists, write policy, login state, and action audit.",
    descriptionZh: "托管 Chromium（Mode A）的功能开关、域名白名单、写入策略、登录态管理与操作审计。",
    icon: Globe,
  },
  {
    id: "cost",
    label: "花费",
    labelEn: "Cost",
    labelZh: "花费控制",
    descriptionEn:
      "Track real spend, subscription-equivalent spend, and active run reservations separately. Off by default; enforce mode holds runs based on budget caps and usage windows.",
    descriptionZh:
      "真钱、订阅等价花费和在跑运行的预留分开观察。默认关闭；执行模式按金额上限和用量窗口决定是否暂缓。",
    icon: Library,
  },
  {
    id: "scheduler",
    label: "Scheduler",
    labelEn: "Scheduler",
    labelZh: "定时调度",
    descriptionEn:
      "System-wide limits of schedules: how close two fires may be, and the run timeout of schedules that follow the default.",
    descriptionZh: "定时任务的全局限制：两次触发的最小间隔，以及采用默认配置的定时任务运行超时。",
    icon: CalendarClock,
  },
  {
    id: "vault",
    label: "Knowledge vault",
    labelEn: "Knowledge vault",
    labelZh: "记忆与知识库",
    descriptionEn:
      "A local folder of Markdown notes, such as an Obsidian vault, or an obs-srv server holding one. The agents of projects that turn it on read every " +
      "note and write only in its writable folders; each write is a git commit in the vault (obs-srv makes its own).",
    descriptionZh:
      "本地 Markdown 笔记目录（如 Obsidian Vault）或 obs-srv 知识库服务。开启该能力的项目 Agent 可读取全部笔记，仅可在授权目录写入，且每次写入均自动提交 Git 记录。",
    icon: Library,
  },
  {
    id: "recording",
    label: "Request recording",
    labelEn: "Request recording",
    labelZh: "请求录制",
    descriptionEn: "Capture model requests and responses for analysis. Recording is on by default.",
    descriptionZh: "捕获模型请求与响应以便排障与分析。默认开启录制。",
    icon: Library,
  },
  {
    id: "gateway",
    label: "Local gateway",
    labelEn: "Local gateway",
    labelZh: "本地网关",
    descriptionEn:
      "Let Anthropic clients on this machine use your OpenAI Chat Completions models through local aliases.",
    descriptionZh: "让本机 Anthropic 客户端通过本地别名调用 OpenAI Chat Completions 协议模型。",
    icon: Cloud,
  },
  {
    id: "transfer",
    label: "Import / Export",
    labelEn: "Import / Export",
    labelZh: "导入与导出",
    descriptionEn:
      "One file with the role settings, the providers and Agent Profiles, the catalog with its files and MCP servers, " +
      "global installs, channels, scenario Managers, their task templates, the scheduler's settings and the " +
      "default Manager's persona.",
    descriptionZh:
      "单文件导出/导入完整配置，涵盖角色设置、供应商与 Agent Profile、能力目录与 MCP、全局安装、渠道、场景管家及其模板、调度限制与默认管家人格。",
    icon: ArrowLeftRight,
  },
  {
    id: "shortcuts",
    label: "Shortcuts",
    labelEn: "Shortcuts",
    labelZh: "快捷键",
    descriptionEn:
      "Customize Workbench keyboard shortcuts locally in this browser, detect binding conflicts, and restore defaults.",
    descriptionZh: "在当前浏览器中自定义工作台快捷键、检测按键冲突并一键恢复默认设置。",
    icon: Keyboard,
  },
] as const satisfies readonly SettingsPageMeta[];

export type SettingsPageItem = (typeof SETTINGS_PAGES)[number];
export type SettingsPageId = SettingsPageItem["id"];

export type SettingsGroupId = "models" | "agents" | "channels" | "runtime" | "system";

export interface SettingsGroup {
  id: SettingsGroupId;
  labelEn: string;
  labelZh: string;
  pages: readonly SettingsPageId[];
}

export const SETTINGS_GROUPS: readonly SettingsGroup[] = [
  {
    id: "models",
    labelEn: "Models & Providers",
    labelZh: "模型与供应商",
    pages: ["providers", "runtimes", AGENT_PROFILE.slug, "models"],
  },
  {
    id: "agents",
    labelEn: "Roles & Workflows",
    labelZh: "角色与编排",
    pages: ["roles", "workflows", "managers", "catalog"],
  },
  {
    id: "channels",
    labelEn: "Chat & Channels",
    labelZh: "对话与渠道",
    pages: ["chat", "channels", "routing", "webhooks"],
  },
  {
    id: "runtime",
    labelEn: "Knowledge & Guardrails",
    labelZh: "知识与治理",
    pages: ["vault", "cost", "security", "scheduler", "browser"],
  },
  {
    id: "system",
    labelEn: "System & Access",
    labelZh: "系统与接入",
    pages: ["clients", "devices", "recording", "gateway", "transfer", "shortcuts"],
  },
] as const;

/** Settings groups displayed in the L1 Sidebar and Settings nav; "agents" (Roles & Workflows) lives in #employee. */
export const SIDEBAR_SETTINGS_GROUPS: readonly SettingsGroup[] = SETTINGS_GROUPS.filter(
  (group) => group.id !== "agents",
);

/** Default page when opening Settings from the L1 Sidebar ("roles" lives in #employee/roles). */
export const DEFAULT_SIDEBAR_SETTINGS_PAGE: SettingsPageId = "providers";

/** Where #settings, and the links from before the pages split, go. */
export const DEFAULT_SETTINGS_PAGE: SettingsPageId = "roles";

export function isSettingsPage(id: string): id is SettingsPageId {
  return SETTINGS_PAGES.some((page) => page.id === id);
}

export function settingsPageItem(id: SettingsPageId): SettingsPageItem | undefined {
  return SETTINGS_PAGES.find((page) => page.id === id);
}

export function settingsPageLabel(
  itemOrId: SettingsPageId | Pick<SettingsPageItem, "id" | "label" | "labelEn" | "labelZh">,
  locale?: Locale,
): string {
  const item = typeof itemOrId === "string" ? settingsPageItem(itemOrId) : itemOrId;
  if (!item) return typeof itemOrId === "string" ? itemOrId : "";
  if (locale === "zh") return item.labelZh;
  if (locale === "en") return item.labelEn;
  return item.label;
}

export function settingsPageDescription(
  itemOrId: SettingsPageId | Pick<SettingsPageItem, "id" | "descriptionEn" | "descriptionZh">,
  locale: Locale = resolveLocale(),
): string {
  const item = typeof itemOrId === "string" ? settingsPageItem(itemOrId) : itemOrId;
  if (!item) return "";
  return locale === "zh" ? item.descriptionZh : item.descriptionEn;
}

export function settingsGroupForPage(id: SettingsPageId): SettingsGroup {
  return SETTINGS_GROUPS.find((group) => group.pages.includes(id)) ?? SETTINGS_GROUPS[0];
}

export function settingsGroupLabel(group: Pick<SettingsGroup, "labelEn" | "labelZh">, locale: Locale): string {
  return locale === "zh" ? group.labelZh : group.labelEn;
}

/** The link to a Settings page, or to something on it: #settings/<page>[/<sub>]. */
export function settingsHref(page: SettingsPageId, sub = ""): string {
  return `#settings/${page}${sub ? `/${sub}` : ""}`;
}
