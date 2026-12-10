// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RuntimesSection } from "@/components/runtime-cards";
import type { Registry, Runtime } from "@/lib/api";
import { LOGIN_HELP, RUNTIME_TYPES } from "@/lib/runtime-catalog";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const INSTALL = "npm install -g --ignore-scripts @earendil-works/pi-coding-agent";
const ROLES = ["manager", "planner", "worker", "reviewer"] as const;
const OLD_VERSION = "1.2.0 from pi --version is older than 1.3.0, the oldest pi Looper supports; upgrade pi and probe again";
const MISSING_FLAGS = "pi --help does not show --mode; upgrade pi to 1.3.0 or newer and probe again";
const TTADK_HINT = "Install TTADK and sign in (ttadk auth login sso), then Re-detect.";

function runtime(fields: Partial<Runtime>): Runtime {
  return {
    runtime_id: "rt-pi", in_process: false, name: "pi", type: "pi", type_label: "pi", executable: "", default_executable: "pi",
    path: "/usr/local/bin/pi", protocols: ["openai-chat", "openai-responses"], version: "1.3.0",
    capabilities: ["run", "resident_session", "resume", "steer", "read_tools", "compaction_events", "mcp"],
    roles: [...ROLES], probed_at: "2026-10-20T00:00:00Z", probe_error: null, builtin: true, profile_count: 1,
    auth_kinds: ["api_key"],
    ...fields,
  };
}

function registry(pi: Runtime | null): Registry {
  return {
    runtime_types: [{
      translated_protocols: [], type: "pi", in_process: false, label: "pi", default_executable: "pi", runtime_id: "rt-pi",
      supported_models: null,
      loads_operator_config: false,
      protocols: ["openai-chat", "openai-responses"],
      capabilities: ["run", "resident_session", "resume", "steer", "read_tools", "compaction_events", "mcp"],
      roles: [...ROLES], auth_kinds: ["api_key"], can_replace_system_prompt: true, replaces_prompt_without_tools: false, replace_system_prompt_refusal: null, can_interrupt: false,
    }],
    runtimes: pi ? [pi] : [],
    providers: [], models: [], profiles: [], vendor_types: [], prices: { as_of: "", sources: [], models: {} },
    limits: { api_formats: [{ family: "anthropic", label: "Anthropic", protocols: [{ protocol: "anthropic-messages", label: "Anthropic Messages" }] }, { family: "openai", label: "OpenAI", protocols: [{ protocol: "openai-responses", label: "OpenAI Responses" }, { protocol: "openai-chat", label: "OpenAI Chat Completions" }] }],
      name_max_chars: 100, models_max: 10, model_fields: [], price_fields: [], protocols: ["openai-chat", "openai-responses"],
      auth_kinds: ["api_key"], effort_levels: [], role_capabilities: { manager: [], planner: [], worker: [], reviewer: [], processor: [], advisor: [], advice_check: [], leads_check: [], outbound_check: [], memory_retro: [], chat_router: [] },
      secret_mask: "", provider_env_owned: [],
    },
  };
}

describe("Agent Runtimes", () => {
  let container: HTMLDivElement;
  let root: Root;
  let body: Registry;
  let calls: { url: string; method: string }[];
  let probeError: string;
  let probedIds: string[];

  beforeEach(() => {
    calls = [];
    probeError = "";
    probedIds = [];
    body = registry(runtime({}));
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      calls.push({ url, method });
      if (url === "/api/v1/registry/view" && method === "POST") return Response.json({ status: "ok", result: body });
      if (url === "/api/v1/runtimes/probe" && method === "POST") {
        const { runtime_id } = JSON.parse(String(init?.body));
        probedIds.push(runtime_id);
        if (probeError) return Response.json({ status: "error", error: { code: "unavailable", message: probeError } }, { status: 503 });
        if (runtime_id.startsWith("rt-ttadk-")) {
          const detected = runtime({ runtime_id, name: runtime_id.slice(3), type: runtime_id.slice(9),
            launcher: "ttadk", default_executable: "ttadk", path: "/usr/local/bin/ttadk" });
          body.runtimes = [...body.runtimes.filter((row) => row.runtime_id !== runtime_id), detected];
          return Response.json({ status: "ok", result: { runtime: detected } });
        }
        expect(runtime_id).toBe(body.runtime_types[0].runtime_id);
        body = registry(runtime({}));
        return Response.json({ status: "ok", result: { runtime: body.runtimes[0] } });
      }
      throw new Error(`unexpected ${method} ${url}`);
    }));
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  const show = async () => {
    await act(async () => root.render(<RuntimesSection />));
  };
  const card = () => {
    const heading = [...container.querySelectorAll("h3")].find((node) => node.textContent === "Pi CLI");
    expect(heading, "Pi CLI card").toBeTruthy();
    return heading!.closest("li")!;
  };
  const fact = (node: HTMLElement, label: string) => {
    const term = [...node.querySelectorAll("dt")].find((item) => item.textContent === label);
    return term?.nextElementSibling?.textContent ?? "";
  };

  const api = () => {
    body.runtime_types[0] = { ...body.runtime_types[0], type: "api", label: "Model API", runtime_id: "rt-api",
      in_process: true, default_executable: "", roles: ["manager"], protocols: ["anthropic-messages", "openai-responses"] };
    body.runtimes[0] = runtime({ runtime_id: "rt-api", type: "api", in_process: true, name: "Model API",
      default_executable: null, path: null, version: "openai 3.37.0 / anthropic 2.3.0", roles: ["manager"] });
  };
  const apiCard = () => [...container.querySelectorAll("h3")]
    .find((node) => node.textContent === "Model API (SDK)")!.closest("li")!;

  it("shows Coco's version and all four roles without offering an install command", async () => {
    body.runtime_types[0] = { ...body.runtime_types[0], type: "coco", label: "coco",
      runtime_id: "rt-coco", default_executable: "coco", roles: ["worker", "reviewer"] };
    body.runtimes = [runtime({ type: "coco", runtime_id: "rt-coco", name: "coco",
      default_executable: "coco", path: null, version: "traecli 0.214.1", roles: ["worker", "reviewer"] })];
    await show();
    const node = [...container.querySelectorAll("h3")].find((h) => h.textContent === "Coco (TRAE CLI)")!.closest("li")!;
    expect(fact(node, "Version")).toContain("traecli 0.214.1");
    expect(fact(node, "Roles")).toBe(
      "Manager: cannot runPlanner: cannot runWorker: can runReviewer: can runProcessor: cannot run");
    expect(node.textContent).not.toContain("Install");
  });

  it("shows the TTADK launcher row and its full probed version beside native Codex", async () => {
    body.runtime_types[0] = { ...body.runtime_types[0], type: "codex", runtime_id: "rt-codex" };
    body.runtimes = [runtime({ type: "codex", runtime_id: "rt-codex" }), runtime({
      type: "codex", runtime_id: "rt-ttadk-codex", name: "ttadk-codex", launcher: "ttadk",
      version: "ttadk 1.0.37 / codex-cli 0.162.0", auth_kinds: ["oauth"],
    })];
    await show();
    const node = [...container.querySelectorAll("li")].find((row) => row.textContent?.includes("TTADK"));
    expect(node, "TTADK runtime card").toBeTruthy();
    expect(node!.querySelector("h3")!.textContent).toBe("ttadk-codex");
    expect(fact(node!, "Version")).toContain("ttadk 1.0.37 / codex-cli 0.162.0");
    const native = [...container.querySelectorAll("h3")].find((h) => h.textContent === "Codex CLI")!.closest("li")!;
    expect(native.textContent).not.toContain("TTADK");
    expect([...container.querySelectorAll("h3")].filter((h) => h.textContent === "ttadk-codex")).toHaveLength(1);
  });

  it.each([
    { type: "codex", version: null, probe_error: "TTADK was not found" },
    { type: "cursor-agent", version: null, probe_error: "TTADK was not found" },
    { type: "codex", version: "ttadk 1.0.37", probe_error: null },
    { type: "cursor-agent", version: "ttadk 1.0.37", probe_error: null },
  ])("gives TTADK recovery guidance when $type's launcher is absent (version: $version)", async ({ type, version, probe_error }) => {
    body.runtimes.push(runtime({ type, runtime_id: `rt-ttadk-${type}`, name: `ttadk-${type}`,
      launcher: "ttadk", default_executable: "ttadk", path: null, version, probe_error }));
    await show();
    const node = [...container.querySelectorAll("h3")].find((h) => h.textContent === `ttadk-${type}`)!.closest("li")!;
    expect(node.textContent).toContain("Not detected");
    expect(node.textContent).toContain(TTADK_HINT);
    expect(fact(node, "Path")).toBe("ttadk is not on the server's PATH");
    expect(node.textContent).not.toContain(RUNTIME_TYPES[type].install);
  });

  it.each(["codex", "cursor-agent"])("keeps the %s tool install hint when TTADK is present", async (type) => {
    body.runtimes.push(runtime({ type, runtime_id: `rt-ttadk-${type}`, name: `ttadk-${type}`,
      launcher: "ttadk", path: "/usr/local/bin/ttadk", version: null, probe_error: `${type} was not found` }));
    await show();
    const node = [...container.querySelectorAll("h3")].find((h) => h.textContent === `ttadk-${type}`)!.closest("li")!;
    expect(node.textContent).toContain("Not detected");
    expect(node.textContent).toContain(RUNTIME_TYPES[type].install);
    expect(node.textContent).not.toContain(TTADK_HINT);
  });

  it("shows both absent TTADK launchers and re-detects them with the existing action", async () => {
    body.runtime_types.push(...["codex", "cursor-agent"].map((type) => ({
      ...body.runtime_types[0], type, runtime_id: `rt-${type}`, default_executable: type,
    })));
    await show();
    for (const name of ["ttadk-codex", "ttadk-cursor-agent"]) {
      const node = [...container.querySelectorAll("h3")].find((h) => h.textContent === name)!.closest("li")!;
      expect(node.textContent).toContain("Not detected");
      expect(node.textContent).toContain(TTADK_HINT);
      expect(fact(node, "Capabilities")).toBe("none");
      const button = node.querySelector("button")!;
      expect(button.getAttribute("aria-label")).toBe(`Re-detect ${name}`);
      await act(async () => button.click());
      expect(probedIds).toContain(`rt-${name}`);
      const updated = [...container.querySelectorAll("h3")].filter((h) => h.textContent === name);
      expect(updated).toHaveLength(1);
      expect(updated[0].closest("li")!.textContent).toContain("Detected");
      expect(updated[0].closest("li")!.textContent).not.toContain(TTADK_HINT);
    }
    expect(calls.filter(({ url }) => url === "/api/v1/runtimes/probe")).toHaveLength(2);
    expect(calls.filter(({ url }) => url === "/api/v1/registry/view")).toHaveLength(3);
  });

  it("warns about personal configuration only for runtime types that load it", async () => {
    body.runtime_types[0] = { ...body.runtime_types[0], type: "codex", runtime_id: "rt-codex" };
    body.runtime_types.push({ ...body.runtime_types[0], type: "cursor-agent", runtime_id: "rt-cursor-agent",
      loads_operator_config: true });
    body.runtimes = [runtime({ type: "codex", runtime_id: "rt-codex" }),
      runtime({ type: "cursor-agent", runtime_id: "rt-cursor-agent" })];
    await show();
    const notice = "Runs with your own Cursor login and HOME: your personal Cursor and Claude Code configuration (rules, hooks, MCP servers, skills, plugins) applies to these runs and cannot be turned off.";
    const cursor = [...container.querySelectorAll("h3")].find((h) => h.textContent === "Cursor CLI")!.closest("li")!;
    expect(cursor.textContent).toContain(notice);
    expect(cursor.querySelector(".text-warning")!.textContent).toBe(notice);
    const native = [...container.querySelectorAll("h3")].find((h) => h.textContent === "Codex CLI")!.closest("li")!;
    expect(native.textContent).not.toContain(notice);
    expect(RUNTIME_TYPES["cursor-agent"]).toEqual({ kind: "CLI", title: "Cursor CLI", install: "curl https://cursor.com/install -fsS | bash" });
    expect(LOGIN_HELP["cursor-agent"]).toEqual({ check: "cursor-agent status", signIn: "cursor-agent login" });
  });

  it.each([false, true])("shows when Agy is missing with a saved runtime: %s", async (saved) => {
    const roles = ["worker", "reviewer"] as const;
    body.runtime_types[0] = { ...body.runtime_types[0], type: "agy", runtime_id: "rt-agy",
      default_executable: "/bin/agy", roles: [...roles] };
    body.runtimes = saved ? [runtime({ runtime_id: "rt-agy", type: "agy", default_executable: "/bin/agy",
      path: null, roles: [...roles] })] : [];
    await show();
    const node = [...container.querySelectorAll("h3")].find((h) => h.textContent === "Agy CLI")!.closest("li")!;
    expect(node.textContent).toContain("Not installed");
    expect(fact(node, "Roles")).toContain("Worker: can runReviewer: can run");
  });

  it("shows that quota is unavailable for the detected Agy version", async () => {
    body.runtime_types[0] = { ...body.runtime_types[0], type: "agy", runtime_id: "rt-agy" };
    body.runtimes = [runtime({ type: "agy", runtime_id: "rt-agy", path: "/bin/agy", version: "1.5.25" })];
    await show();
    const node = [...container.querySelectorAll("h3")].find((h) => h.textContent === "Agy CLI")!.closest("li")!;
    expect(fact(node, "Quota")).toBe("Unavailable for this Agy version");
  });

  it("shows an in-process runtime without PATH guidance", async () => {
    api();
    await show();
    const node = apiCard();
    expect(fact(node, "Path")).toBe("Runs inside looper serve");
    expect(fact(node, "Version")).toContain("openai 3.37.0 / anthropic 2.3.0");
    expect(fact(node, "Roles")).toContain("Manager: can runPlanner: cannot run");
    expect(node.textContent).toContain("Comes with Looper; Re-detect checks its Python package.");
    expect(node.textContent).not.toContain("PATH");
    expect(node.querySelector("button")!.getAttribute("aria-label")).toBe("Re-detect Model API (SDK)");
  });

  it("shows the package probe failure without a path fact or install command", async () => {
    api();
    const error = "the anthropic Python package is not installed with this Looper; reinstall Looper";
    body.runtimes[0] = { ...body.runtimes[0], version: null, probe_error: error, roles: [], capabilities: [] };
    await show();
    const node = apiCard();
    expect(node.textContent).toContain("Not detected");
    expect([...node.querySelectorAll("dt")].map((term) => term.textContent)).not.toContain("Path");
    expect(node.querySelector("p")!.textContent).toBe(error);
    expect(node.textContent).not.toMatch(/PATH|Install:/);
  });

  it("shows the initial package failure before a runtime has been registered", async () => {
    api();
    const error = "the anthropic Python package is not installed with this Looper; reinstall Looper";
    body.runtime_types[0].probe_error = error;
    body.runtimes = [];
    await show();
    expect(apiCard().textContent).toContain("Not detected");
    expect(apiCard().querySelector("p")!.textContent).toBe(error);
    expect([...apiCard().querySelectorAll("dt")].map((term) => term.textContent)).not.toContain("Path");
  });

  it("keeps both planned SDKs without a separate Norma runtime", async () => {
    api();
    await show();
    const titles = [...container.querySelectorAll("h3")].map((node) => node.textContent);
    expect(titles).toEqual(["Model API (SDK)", "ttadk-coco", "ttadk-codex", "ttadk-cursor-agent", "Claude Code SDK", "OpenAI Agents SDK"]);
    expect(RUNTIME_TYPES.api).toEqual({ kind: "SDK", title: "Model API (SDK)" });
  });

  it("names pi, shows the install command, and has no login help", () => {
    expect(RUNTIME_TYPES.pi).toEqual({ kind: "CLI", title: "Pi CLI", install: INSTALL });
    expect(LOGIN_HELP).not.toHaveProperty("pi");
  });

  it("keeps a referenced custom executable visible", async () => {
    body.runtimes.push(runtime({ runtime_id: "rt-custom", builtin: false, name: "Project Pi",
      executable: "project-pi", path: "/opt/project-pi", profile_count: 2 }));
    await show();
    const node = [...container.querySelectorAll("h3")].find((h) => h.textContent === "Project Pi")!.closest("li")!;
    expect(node.textContent).toContain("custom");
    expect(node.textContent).not.toContain("legacy");
    expect(fact(node, "Path")).toBe("/opt/project-pi");
    expect(fact(node, "Agent Profiles")).toContain("2");
  });

  it("shows a detected pi with four roles and no login", async () => {
    await show();
    const node = card();
    expect(node.textContent).toContain("CLI");
    expect(node.textContent).toContain("Detected");
    expect(fact(node, "Version")).toContain("1.3.0");
    expect(fact(node, "Path")).toContain("/usr/local/bin/pi");
    expect(fact(node, "Roles").match(/: can run/g)).toHaveLength(4);
    expect(fact(node, "Roles").match(/: cannot run/g)).toEqual([": cannot run"]);  // the processor's
    expect(node.textContent).toContain("Found as pi on the server's PATH.");
    expect(node.textContent).not.toMatch(/login/i);
    expect([...node.querySelectorAll("button")].map((button) => button.textContent)).toEqual(["Re-detect"]);
  });

  it.each([
    ["1.2.0", OLD_VERSION],
    ["1.3.0", MISSING_FLAGS],
  ])("keeps the probe error for version %s when capabilities are unavailable", async (version, probeError) => {
    body = registry(runtime({ version, probe_error: probeError, capabilities: [], roles: [] }));
    await show();
    const node = card();
    expect(node.textContent).toContain("Not detected");
    expect(fact(node, "Version")).toContain(version);
    expect(fact(node, "Version")).toContain(probeError);
    expect(fact(node, "Capabilities")).toBe("none");
    expect(fact(node, "Roles").match(/: cannot run/g)).toHaveLength(5);
    expect(node.textContent).toContain(INSTALL);
    expect(node.textContent).not.toMatch(/login/i);
  });

  it("shows a re-detect failure and keeps the current runtime without reloading", async () => {
    await show();
    probeError = "The executable could not be probed";
    await act(async () => card().querySelector("button")!.click());
    expect(card().querySelector('[role="alert"]')?.textContent).toContain(probeError);
    expect(fact(card(), "Version")).toContain("1.3.0");
    expect(calls.filter(({ url }) => url === "/api/v1/registry/view")).toHaveLength(1);
    expect(card().querySelector("button")!.disabled).toBe(false);
  });

  it("re-detects pi and replaces the probe error", async () => {
    body = registry(runtime({ version: "1.2.0", probe_error: OLD_VERSION, capabilities: [], roles: [] }));
    await show();
    const probe = card().querySelector("button")!;
    expect(probe.getAttribute("aria-label")).toBe("Re-detect Pi CLI");
    await act(async () => probe.click());
    expect(calls).toContainEqual({ url: "/api/v1/runtimes/probe", method: "POST" });
    const node = card();
    expect(node.textContent).toContain("Detected");
    expect(fact(node, "Version")).toContain("1.3.0");
    expect(fact(node, "Version")).not.toContain(OLD_VERSION);
    expect(fact(node, "Roles").match(/: can run/g)).toHaveLength(4);
  });
});
