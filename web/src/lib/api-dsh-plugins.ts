import { callV1, confirmV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";

export interface DshPluginVersion {
  fingerprint: string;
  version: string;
  tools: string[];
  config_keys: string[];
  engines_dsh: string;
  files: number;
  registered_at: number;
}

export interface DshPlugin {
  name: string;
  selected: string | null;
  versions: DshPluginVersion[];
}

export interface DshPluginsListing {
  plugins: DshPlugin[];
  builtin_allowlist: string[];
}

export interface DshPluginsSwitch {
  enabled: boolean;
}

export interface DshPluginRemoved {
  name: string;
  removed_versions: number;
}

export const DSH_PLUGIN_SANDBOX_WARNING = "插件工具不受 DSH 沙箱约束，在进程内以操作者身份执行。";
export const DSH_PLUGIN_KEY_WARNING = "在准入网关上线之前，插件还能读到这个 Profile 的模型 API key。";
export const DSH_PLUGIN_REGISTER_CLI = "loopercli dsh-plugins register --source /path/to/plugin --operator-token-file -";
export const DSH_PLUGIN_CONFIRM_CLI = "loopercli confirm <confirmation_id> --operator-token-file -";

export const SHORT_FINGERPRINT_LEN = 12;

/** Short and full SHA-256 of the empty plugin config `{}` (matches `dsh_plugins.config_digest({})`). */
export const EMPTY_PLUGIN_CONFIG_SHA256 = "44136fa355b3";
const EMPTY_PLUGIN_CONFIG_SHA256_FULL =
  "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a";

/** True when a saved plugin carries a non-empty (or unknown) CLI-configured config that the dashboard cannot preserve. */
export function hasCustomPluginConfig(configSha256?: string | null): boolean {
  return configSha256 !== EMPTY_PLUGIN_CONFIG_SHA256 && configSha256 !== EMPTY_PLUGIN_CONFIG_SHA256_FULL;
}

/** Reserved launch-patch ids (matches `looper/agents/engine_options.py::RESERVED_IDS`). */
const RESERVED_IDS = new Set([
  "agent-default-model",
  "llm-deepseek",
  "sandbox-policy",
  "approval",
  "compaction-basic",
  "system-prompt",
  "looper-dsh-guard",
  "looper-dsh-bash",
  "looper-registered-plugin",
]);

const ID_MAX_LEN = 64;

export function shortFingerprint(fingerprint: string): string {
  return fingerprint.slice(0, SHORT_FINGERPRINT_LEN);
}

/** Derive a valid, unique, non-reserved `engine_options.dsh_plugins[].id` from a package name. */
export function pluginEntryId(name: string, used: Set<string>): string {
  let base = name
    .toLowerCase()
    .replace(/^@/, "")
    .replace(/[^a-z0-9._-]+/g, "-")
    .replace(/-+/g, "-")
    .replace(/^[^a-z0-9]+/, "")
    .replace(/-+$/, "");
  if (!base) base = "plugin";
  if (RESERVED_IDS.has(base)) base = `p-${base}`;
  base = base.slice(0, ID_MAX_LEN);
  if (!used.has(base)) {
    used.add(base);
    return base;
  }
  for (let i = 2; ; i += 1) {
    const suffix = `-${i}`;
    const candidate = `${base.slice(0, ID_MAX_LEN - suffix.length)}${suffix}`;
    if (!used.has(candidate) && !RESERVED_IDS.has(candidate)) {
      used.add(candidate);
      return candidate;
    }
  }
}

export function isPendingConfirmation(value: unknown): value is V1PendingConfirmation {
  return Boolean(value) && typeof value === "object" && (value as { status?: string }).status === "needs_confirmation";
}

export async function fetchDshPlugins(signal?: AbortSignal): Promise<DshPluginsListing> {
  const result = await callV1<DshPluginsListing>("/api/v1/dsh_plugins/list", {}, { signal });
  if (isPendingConfirmation(result)) throw new V1Error(202, "unavailable", result.impact);
  return {
    plugins: Array.isArray(result?.plugins) ? result.plugins : [],
    builtin_allowlist: Array.isArray(result?.builtin_allowlist) ? result.builtin_allowlist : [],
  };
}

export async function selectDshPluginVersion(
  name: string,
  fingerprint: string,
): Promise<{ name: string; selected: string }> {
  const result = await callV1<{ name: string; selected: string }>("/api/v1/dsh_plugins/select", { name, fingerprint });
  if (isPendingConfirmation(result)) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export function unregisterDshPlugin(
  name: string,
  confirmation?: V1PendingConfirmation,
): Promise<DshPluginRemoved | V1PendingConfirmation> {
  return confirmation
    ? confirmV1<DshPluginRemoved>(confirmation.confirmation_id, confirmation.session)
    : callV1<DshPluginRemoved>("/api/v1/dsh_plugins/unregister", { name });
}

export async function fetchDshPluginsSwitch(signal?: AbortSignal): Promise<DshPluginsSwitch> {
  const result = await callV1<DshPluginsSwitch>("/api/v1/dsh_plugins/switch_get", {}, { signal });
  if (isPendingConfirmation(result)) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export function updateDshPluginsSwitch(
  enabled: boolean,
  confirmation?: V1PendingConfirmation,
): Promise<DshPluginsSwitch | V1PendingConfirmation> {
  return confirmation
    ? confirmV1<DshPluginsSwitch>(confirmation.confirmation_id, confirmation.session)
    : callV1<DshPluginsSwitch>("/api/v1/dsh_plugins/switch_update", { enabled });
}
