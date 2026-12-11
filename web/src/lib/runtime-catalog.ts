/** What the dashboard says about each runtime type beyond what the server reports: its kind and how to install
 * it. The server's runtime types (`Registry.runtime_types`) are the ones that can run; the planned ones cannot
 * be selected yet. */

export type RuntimeKind = "CLI" | "SDK";

export interface RuntimeTypeInfo {
  kind: RuntimeKind;
  /** The product name, as a card titles it. */
  title: string;
  /** The command that installs it, when there is one to give. */
  install?: string;
}

export const RUNTIME_TYPES: Record<string, RuntimeTypeInfo> = {
  api: { kind: "SDK", title: "Model API (SDK)" },
  "claude-code": { kind: "CLI", title: "Claude Code CLI", install: "npm install -g @anthropic-ai/claude-code" },
  codex: { kind: "CLI", title: "Codex CLI", install: "npm install -g @openai/codex" },
  coco: { kind: "CLI", title: "Coco (TRAE CLI)" },
  "cursor-agent": { kind: "CLI", title: "Cursor CLI", install: "curl https://cursor.com/install -fsS | bash" },
  omp: { kind: "CLI", title: "OMP CLI" },
  grok: { kind: "CLI", title: "Grok CLI" },
  dsh: { kind: "CLI", title: "DSH CLI", install: "npm install -g @deepseek-ai/dsh@0.2.2-rc.5" },
  agy: { kind: "CLI", title: "Agy CLI" },
  pi: { kind: "CLI", title: "Pi CLI", install: "npm install -g --ignore-scripts @earendil-works/pi-coding-agent" },
};

/** How the operator checks a runtime's own login on the server's machine, and signs in again (`how`: with what). */
export interface RuntimeLoginHelp {
  /** The command that reports the login; none when the runtime has no such command. */
  check?: string;
  signIn: string;
  how?: string;
}

export const LOGIN_HELP: Record<string, RuntimeLoginHelp> = {
  codex: { check: "codex login status", signIn: "codex login", how: "with ChatGPT" },
  coco: { check: "coco login status", signIn: "coco login" },
  agy: { signIn: "agy" },
  grok: { signIn: "grok login" },
  "cursor-agent": { check: "cursor-agent status", signIn: "cursor-agent login" },
};

/** Whether a runtime login the server reports can run: ChatGPT or a signed-in CLI login. */
export function loginUsable(state: string): boolean {
  return state === "chatgpt" || state === "logged_in";
}

/** Runtime types Looper does not run yet. */
export const PLANNED_RUNTIMES: { title: string; kind: RuntimeKind }[] = [
  { title: "Claude Code SDK", kind: "SDK" },
  { title: "OpenAI Agents SDK", kind: "SDK" },
];

const ROLE_LABELS: Record<string, string> = {
  manager: "Manager",
  planner: "Planner",
  worker: "Worker",
  reviewer: "Reviewer",
  explorer: "Explorer",
  processor: "Processor",
  advisor: "Advisor",
  advice_check: "Advice check",
  leads_check: "Leads check",
  memory_draft: "Memory draft",
  memory_retro: "Memory retro",
  chat_router: "Chat Router",
  outbound_check: "对外动作审查",
  task_manager: "Task Manager",
};

/** Whether a registered profile cannot run ``role``. The task Manager is not a capability role: only Claude Code can. */
export function profileCannotRun(profile: { roles: readonly string[]; runtime_type: string }, role: string): boolean {
  return role === "task_manager" ? profile.runtime_type !== "claude-code" : !profile.roles.includes(role);
}

export function roleLabel(role: string): string {
  return ROLE_LABELS[role] ?? role;
}
