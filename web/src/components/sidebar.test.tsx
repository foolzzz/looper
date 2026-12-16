// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Sidebar, type Page } from "@/components/sidebar";
import { WaitingGatesProvider } from "@/lib/use-waiting-gates";
import { fetchGates, fetchOverview, type GateList } from "@/lib/api";

vi.mock("@/lib/api", async (original) => ({
  ...await original<typeof import("@/lib/api")>(),
  fetchGates: vi.fn(),
  fetchOverview: vi.fn(),
}));
vi.mock("@/components/sign-out", () => ({ SignOut: () => null }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const gates = (waiting: number): GateList => ({
  gates: [], total: 0, limit: 1, offset: 0, next_cursor: null, has_more: false,
  counts: { open: waiting, waiting_user: waiting, waiting_planner: 0, closed: 0, all: waiting },
});

let root: Root;
let host: HTMLElement;
const onNavigate = vi.fn();

let activePage: Page = "settings";

async function render() {
  await act(async () => {
    root.render(
      <WaitingGatesProvider>
        <Sidebar
          activePage={activePage}
          activeSettingsPage={activePage === "settings" ? "roles" : null}
          activeProjectId={null}
          onNavigate={onNavigate}
          onOpenProject={vi.fn()}
          onOpenSettings={vi.fn()}
          open
          onClose={vi.fn()}
        />
      </WaitingGatesProvider>,
    );
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  window.localStorage.clear();
  window.history.replaceState(null, "", "#settings/roles");
  vi.mocked(fetchGates).mockResolvedValue(gates(2));
  onNavigate.mockClear();
  vi.mocked(fetchOverview).mockResolvedValue({} as never);
  activePage = "settings";
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});
afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe("Sidebar global navigation", () => {
  it("shows Work 工作台 and 数字员工 in primary nav while keeping Settings, theme switcher, and version", async () => {
    await render();
    const buttons = [...host.querySelectorAll("nav")[0].querySelectorAll("button")];
    const labels = buttons.map((b) => (b.textContent ?? "").replace(/\d+\+?$/, "").trim());
    expect(labels).toEqual(["Work 工作台", "数字员工"]);
    expect(host.querySelector('section[aria-label="Projects"]')).toBeNull();
    act(() => buttons[0].click());
    expect(onNavigate).toHaveBeenCalledWith("work");

    act(() => buttons[1].click());
    expect(onNavigate).toHaveBeenCalledWith("employee");
  });

  it("highlights Digital Employee nav item instead of Work when activePage is employee", async () => {
    activePage = "employee";
    window.history.replaceState(null, "", "#employee");
    await render();
    const buttons = [...host.querySelectorAll("nav")[0].querySelectorAll("button")];
    expect(buttons[0].getAttribute("aria-current")).toBeNull();
    expect(buttons[1].getAttribute("aria-current")).toBe("page");
  });

  it("keeps sidebar width stable across L1 switches and opens Settings directly from 48px rail", async () => {
    const onOpenSettings = vi.fn();
    await act(async () => {
      root.render(
        <WaitingGatesProvider>
          <Sidebar
            activePage="work"
            activeSettingsPage={null}
            activeProjectId={null}
            onNavigate={onNavigate}
            onOpenProject={vi.fn()}
            onOpenSettings={onOpenSettings}
            open
            onClose={vi.fn()}
          />
        </WaitingGatesProvider>,
      );
    });
    expect(host.querySelector("aside")?.getAttribute("data-collapsed")).toBe("true");

    // Switching L1 route to settings does not jump the sidebar open from 48px to 224px.
    await act(async () => {
      root.render(
        <WaitingGatesProvider>
          <Sidebar
            activePage="settings"
            activeSettingsPage="providers"
            activeProjectId={null}
            onNavigate={onNavigate}
            onOpenProject={vi.fn()}
            onOpenSettings={onOpenSettings}
            open
            onClose={vi.fn()}
          />
        </WaitingGatesProvider>,
      );
    });
    expect(host.querySelector("aside")?.getAttribute("data-collapsed")).toBe("true");
    const settingsBtn = host.querySelector<HTMLButtonElement>('nav[aria-label="设置"] > button')!;
    expect(settingsBtn.getAttribute("aria-current")).toBe("page");
    act(() => { settingsBtn.click(); });
    expect(onOpenSettings).toHaveBeenCalledWith("providers");
  });

  it("shows waiting gates badge on Work 工作台 with singular/plural labels and 99+ cap", async () => {
    await render();
    expect(host.querySelector('[aria-label="2 gates waiting for you"]')?.textContent).toBe("2");

    vi.mocked(fetchGates).mockResolvedValue(gates(1));
    act(() => root.unmount());
    root = createRoot(host);
    await render();
    expect(host.querySelector('[aria-label="1 gate waiting for you"]')?.textContent).toBe("1");

    vi.mocked(fetchGates).mockResolvedValue(gates(150));
    act(() => root.unmount());
    root = createRoot(host);
    await render();
    expect(host.querySelector('[aria-label="150 gates waiting for you"]')?.textContent).toBe("99+");

    vi.mocked(fetchGates).mockResolvedValue(gates(0));
    act(() => root.unmount());
    root = createRoot(host);
    await render();
    expect(host.querySelector('[aria-label*="waiting for you"]')).toBeNull();
  });

  it.each(["work", "dashboard", "tasks", "ledger", "gates", "schedules", "messages", "memory", "intents"] as const)(
    "marks Work 工作台 active when activePage is %s",
    async (page) => {
      activePage = page;
      await render();
      const workBtn = [...host.querySelectorAll("nav")[0].querySelectorAll("button")].find((b) =>
        b.textContent?.includes("Work 工作台"),
      )!;
      expect(workBtn.getAttribute("aria-current")).toBe("page");
      expect(workBtn.className).toContain("text-primary");
    },
  );
});

describe("Sidebar version label", () => {
  it("shows the overview's version next to the brand", async () => {
    vi.mocked(fetchOverview).mockResolvedValue({ version: "2.13.1" } as never);
    await render();
    const label = host.querySelector('[title="2.13.1"]');
    expect(label?.textContent).toBe("v2.13.1");
    expect(label?.className).toContain("whitespace-nowrap");
  });

  it("shows nothing when the overview has no version", async () => {
    vi.mocked(fetchOverview).mockResolvedValue({} as never);
    await render();
    expect(host.textContent).toContain("Looper");
    expect(host.textContent).not.toMatch(/v\d/);
  });

  it("shows nothing while loading", async () => {
    vi.mocked(fetchOverview).mockReturnValue(new Promise(() => {}));
    await render();
    expect(host.textContent).not.toMatch(/v\d/);
  });
});

describe("Sidebar 48px icon rail, Work default, and drag resize", () => {
  const collapseButton = () => host.querySelector<HTMLButtonElement>("button[data-sidebar-collapse]");
  const resizeHandle = () => host.querySelector<HTMLElement>('[role="separator"][aria-label="调整导航栏宽度"]');

  beforeEach(() => {
    window.localStorage.clear();
  });

  it("defaults to 48px icon-only rail on Work family pages when collapsed preference is unset, and respects explicit false", async () => {
    activePage = "work";
    await render();
    const aside = host.querySelector("aside")!;
    expect(aside.getAttribute("data-collapsed")).toBe("true");
    expect(aside.className).toContain("lg:w-12");
    expect(aside.getAttribute("data-sidebar-width")).toBe("48");

    await act(async () => { collapseButton()!.click(); });
    expect(window.localStorage.getItem("looper.sidebar.collapsed")).toBe("false");
    expect(aside.getAttribute("data-collapsed")).toBeNull();
    expect(aside.className).not.toContain("lg:w-12");

    act(() => root.unmount());
    root = createRoot(host);
    await render();
    expect(host.querySelector("aside")?.getAttribute("data-collapsed")).toBeNull();
  });

  it("collapses to a 48px icon-only rail via button or Cmd/Ctrl+B, remembers state, and keeps labels", async () => {
    activePage = "settings";
    await render();

    const aside = host.querySelector("aside")!;
    expect(aside.getAttribute("data-collapsed")).toBeNull();
    expect(aside.className).toContain("w-56");
    expect(aside.className).not.toContain("lg:w-12");
    expect(collapseButton()?.getAttribute("aria-label")).toBe("收起侧栏");
    expect(collapseButton()?.getAttribute("aria-expanded")).toBe("true");

    await act(async () => { collapseButton()!.click(); });
    expect(window.localStorage.getItem("looper.sidebar.collapsed")).toBe("true");
    expect(aside.getAttribute("data-collapsed")).toBe("true");
    expect(aside.className).toContain("lg:w-12");
    expect(collapseButton()?.getAttribute("aria-label")).toBe("展开侧栏");
    expect(collapseButton()?.getAttribute("aria-expanded")).toBe("false");

    const navButtons = [...host.querySelectorAll("nav")[0].querySelectorAll("button")];
    expect(navButtons.length).toBe(2);
    expect(navButtons[0].getAttribute("title")).toBe("Work 工作台");
    expect(navButtons[0].getAttribute("aria-label")).toBe("Work 工作台");
    expect(navButtons[0].querySelector("span")?.className).toContain("lg:hidden");
    expect(navButtons[0].querySelector('[aria-label="2 gates waiting for you"]')?.className).toContain("lg:absolute");
    expect(navButtons[1].getAttribute("title")).toBe("数字员工");
    expect(navButtons[1].getAttribute("aria-label")).toBe("数字员工");
    expect(navButtons[1].querySelector("span")?.className).toContain("lg:hidden");

    const settingsButton = host.querySelector<HTMLButtonElement>('nav[aria-label="设置"] > button')!;
    expect(settingsButton.getAttribute("title")).toBe("设置");
    expect(settingsButton.getAttribute("aria-label")).toBe("设置");

    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "b", ctrlKey: true, bubbles: true, cancelable: true }));
    });
    expect(aside.getAttribute("data-collapsed")).toBeNull();
    expect(window.localStorage.getItem("looper.sidebar.collapsed")).toBe("false");

    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "b", metaKey: true, bubbles: true, cancelable: true }));
    });
    expect(aside.getAttribute("data-collapsed")).toBe("true");
    expect(window.localStorage.getItem("looper.sidebar.collapsed")).toBe("true");
  });

  it("resizes width smoothly between 168px and 300px, persists looper.sidebar.width, and collapses below 112px", async () => {
    activePage = "settings";
    await render();
    const aside = host.querySelector("aside")!;
    const handle = resizeHandle()!;
    expect(handle).not.toBeNull();
    expect(aside.getAttribute("data-sidebar-width")).toBe("224");

    await act(async () => {
      handle.dispatchEvent(new PointerEvent("pointerdown", { clientX: 224, button: 0, pointerId: 1, bubbles: true }));
      handle.dispatchEvent(new PointerEvent("pointermove", { clientX: 280, button: 0, pointerId: 1, bubbles: true }));
      handle.dispatchEvent(new PointerEvent("pointerup", { clientX: 280, button: 0, pointerId: 1, bubbles: true }));
    });
    expect(aside.getAttribute("data-sidebar-width")).toBe("280");
    expect(window.localStorage.getItem("looper.sidebar.width")).toBe("280");

    await act(async () => {
      handle.dispatchEvent(new PointerEvent("pointerdown", { clientX: 280, button: 0, pointerId: 2, bubbles: true }));
      handle.dispatchEvent(new PointerEvent("pointermove", { clientX: 500, button: 0, pointerId: 2, bubbles: true }));
      handle.dispatchEvent(new PointerEvent("pointerup", { clientX: 500, button: 0, pointerId: 2, bubbles: true }));
    });
    expect(aside.getAttribute("data-sidebar-width")).toBe("300");
    expect(window.localStorage.getItem("looper.sidebar.width")).toBe("300");

    await act(async () => {
      handle.dispatchEvent(new PointerEvent("pointerdown", { clientX: 300, button: 0, pointerId: 3, bubbles: true }));
      handle.dispatchEvent(new PointerEvent("pointermove", { clientX: 90, button: 0, pointerId: 3, bubbles: true }));
      handle.dispatchEvent(new PointerEvent("pointerup", { clientX: 90, button: 0, pointerId: 3, bubbles: true }));
    });
    expect(aside.getAttribute("data-collapsed")).toBe("true");
    expect(aside.className).toContain("lg:w-12");
    expect(window.localStorage.getItem("looper.sidebar.collapsed")).toBe("true");
  });

  it("renders expanded and still toggles when reading the collapsed flag throws", async () => {
    activePage = "settings";
    const getSpy = vi.spyOn(window.localStorage, "getItem").mockImplementation(() => {
      throw new Error("SecurityError");
    });
    const setSpy = vi.spyOn(window.localStorage, "setItem").mockImplementation(() => {
      throw new Error("QuotaExceededError");
    });
    try {
      await render();
      const aside = host.querySelector("aside");
      expect(aside?.getAttribute("data-collapsed")).toBeNull();
      expect(aside?.className).toContain("w-56");
      expect(aside?.className).not.toContain("lg:w-12");
      await act(async () => { collapseButton()!.click(); });
      expect(host.querySelector("aside")?.getAttribute("data-collapsed")).toBe("true");
      await act(async () => { collapseButton()!.click(); });
      expect(host.querySelector("aside")?.getAttribute("data-collapsed")).toBeNull();
    } finally {
      getSpy.mockRestore();
      setSpy.mockRestore();
    }
  });

  it("keeps narrow-screen drawer behaviour unchanged even when collapsed is stored", async () => {
    window.localStorage.setItem("looper.sidebar.collapsed", "true");
    const onClose = vi.fn();
    await act(async () => {
      root.render(
        <WaitingGatesProvider>
          <Sidebar
            activePage="settings"
            activeSettingsPage="roles"
            activeProjectId={null}
            onNavigate={onNavigate}
            onOpenProject={vi.fn()}
            onOpenSettings={vi.fn()}
            open={false}
            onClose={onClose}
          />
        </WaitingGatesProvider>,
      );
    });
    const closedAside = host.querySelector("aside")!;
    expect(closedAside.className).toContain("w-56");
    expect(closedAside.className).toContain("invisible");
    expect(closedAside.className).toContain("-translate-x-full");

    await act(async () => {
      root.render(
        <WaitingGatesProvider>
          <Sidebar
            activePage="settings"
            activeSettingsPage="roles"
            activeProjectId={null}
            onNavigate={onNavigate}
            onOpenProject={vi.fn()}
            onOpenSettings={vi.fn()}
            open={true}
            onClose={onClose}
          />
        </WaitingGatesProvider>,
      );
    });
    const openAside = host.querySelector("aside")!;
    expect(openAside.className).toContain("w-56");
    expect(openAside.className).toContain("visible");
    expect(openAside.className).toContain("translate-x-0");
    const closeBtn = host.querySelector<HTMLButtonElement>('button[aria-label="关闭导航"]')!;
    expect(closeBtn.className).toContain("lg:hidden");
    act(() => { closeBtn.click(); });
    expect(onClose).toHaveBeenCalledOnce();
    expect(collapseButton()?.className).toContain("hidden");
    expect(collapseButton()?.className).toContain("lg:flex");
  });
});

describe("Sidebar locale switcher", () => {
  it("switches between pure English and pure Chinese and persists looper.locale", async () => {
    activePage = "settings";
    await act(async () => {
      root.render(
        <WaitingGatesProvider>
          <Sidebar
            activePage="settings"
            activeSettingsPage="roles"
            activeProjectId={null}
            onNavigate={onNavigate}
            onOpenProject={vi.fn()}
            onOpenSettings={vi.fn()}
            onOpenCommandPalette={vi.fn()}
            open
            onClose={vi.fn()}
          />
        </WaitingGatesProvider>,
      );
    });

    const enBtn = host.querySelector<HTMLButtonElement>('button[data-locale-option="en"]')!;
    const zhBtn = host.querySelector<HTMLButtonElement>('button[data-locale-option="zh"]')!;
    expect(zhBtn.getAttribute("aria-pressed")).toBe("true");
    expect(enBtn.getAttribute("aria-pressed")).toBe("false");

    await act(async () => { enBtn.click(); });
    expect(window.localStorage.getItem("looper.locale")).toBe("en");
    expect(enBtn.getAttribute("aria-pressed")).toBe("true");
    expect(
      [...host.querySelectorAll("nav")[0].querySelectorAll("button")].map((b) =>
        (b.textContent ?? "").replace(/\d+\+?$/, "").trim(),
      ),
    ).toEqual(["Work", "Digital Employee"]);
    expect(host.querySelector('button[data-sidebar-collapse]')?.getAttribute("aria-label")).toBe("Collapse sidebar");
    expect(host.querySelector('nav[aria-label="Settings"] > button')?.textContent).toContain("Settings");
    expect(host.querySelector('button[aria-label="Close navigation"]')).not.toBeNull();
    expect(host.textContent).toContain("Search / Jump…");
    expect(host.textContent).toContain("Light");
    expect(host.textContent).toContain("Dark");
    expect(host.textContent).toContain("Auto");
    expect(host.textContent).toContain("Looper Agent System");

    await act(async () => { zhBtn.click(); });
    expect(window.localStorage.getItem("looper.locale")).toBe("zh");
    expect(zhBtn.getAttribute("aria-pressed")).toBe("true");
    expect(
      [...host.querySelectorAll("nav")[0].querySelectorAll("button")].map((b) =>
        (b.textContent ?? "").replace(/\d+\+?$/, "").trim(),
      ),
    ).toEqual(["工作台", "数字员工"]);
    expect(host.querySelector('button[data-sidebar-collapse]')?.getAttribute("aria-label")).toBe("收起侧栏");
    expect(host.querySelector('nav[aria-label="设置"] > button')?.textContent).toContain("设置");
    expect(host.querySelector('button[aria-label="关闭导航"]')).not.toBeNull();
    expect(host.textContent).toContain("搜索 / 跳转…");
    expect(host.textContent).toContain("浅色");
    expect(host.textContent).toContain("深色");
    expect(host.textContent).toContain("自动");
    expect(host.textContent).toContain("Looper 智能体系统");
  });

  it("renders a single compact toggle button in collapsed rail mode", async () => {
    activePage = "work";
    await render();
    const toggle = host.querySelector<HTMLButtonElement>("button[data-locale-toggle]")!;
    expect(toggle).not.toBeNull();
    expect(toggle.textContent?.trim()).toBe("中");

    await act(async () => { toggle.click(); });
    expect(window.localStorage.getItem("looper.locale")).toBe("en");
    expect(toggle.textContent?.trim()).toBe("EN");
    expect(host.querySelectorAll("nav")[0].querySelector("button")?.getAttribute("aria-label")).toBe("Work");

    await act(async () => { toggle.click(); });
    expect(window.localStorage.getItem("looper.locale")).toBe("zh");
    expect(toggle.textContent?.trim()).toBe("中");
    expect(host.querySelectorAll("nav")[0].querySelector("button")?.getAttribute("aria-label")).toBe("工作台");
  });
});

describe("Sidebar Settings 5-group consolidation", () => {
  it("renders the 5 consolidated Settings groups in expanded sidebar, highlights active group, and routes to first page", async () => {
    const onOpenSettings = vi.fn();
    await act(async () => {
      root.render(
        <WaitingGatesProvider>
          <Sidebar
            activePage="settings"
            activeSettingsPage="webhooks"
            activeProjectId={null}
            onNavigate={onNavigate}
            onOpenProject={vi.fn()}
            onOpenSettings={onOpenSettings}
            open
            onClose={vi.fn()}
          />
        </WaitingGatesProvider>,
      );
    });

    const groupButtons = [...host.querySelectorAll<HTMLButtonElement>("#sidebar-settings-pages button[data-sidebar-settings-group]")];
    expect(groupButtons).toHaveLength(5);
    expect(groupButtons.map((b) => b.getAttribute("data-sidebar-settings-group"))).toEqual([
      "models",
      "agents",
      "channels",
      "runtime",
      "system",
    ]);
    expect(groupButtons.map((b) => b.textContent?.trim())).toEqual([
      "模型与供应商",
      "角色与编排",
      "对话与渠道",
      "知识与治理",
      "系统与接入",
    ]);

    // "webhooks" belongs to "channels" group
    const channelsBtn = groupButtons.find((b) => b.getAttribute("data-sidebar-settings-group") === "channels")!;
    expect(channelsBtn.getAttribute("aria-current")).toBe("true");
    expect(channelsBtn.className).toContain("text-primary");
    for (const btn of groupButtons) {
      if (btn !== channelsBtn) {
        expect(btn.getAttribute("aria-current")).toBeNull();
      }
    }

    // Clicking a group opens its primary page (group.pages[0])
    const runtimeBtn = groupButtons.find((b) => b.getAttribute("data-sidebar-settings-group") === "runtime")!;
    act(() => { runtimeBtn.click(); });
    expect(onOpenSettings).toHaveBeenCalledWith("vault");

    // Switching locale to EN translates the 5 group labels
    const enBtn = host.querySelector<HTMLButtonElement>('button[data-locale-option="en"]')!;
    await act(async () => { enBtn.click(); });
    expect(groupButtons.map((b) => b.textContent?.trim())).toEqual([
      "Models & Providers",
      "Roles & Workflows",
      "Chat & Channels",
      "Knowledge & Guardrails",
      "System & Access",
    ]);
  });

  it("opens DEFAULT_SETTINGS_PAGE from collapsed 48px rail when not on a Settings page", async () => {
    const onOpenSettings = vi.fn();
    await act(async () => {
      root.render(
        <WaitingGatesProvider>
          <Sidebar
            activePage="work"
            activeSettingsPage={null}
            activeProjectId={null}
            onNavigate={onNavigate}
            onOpenProject={vi.fn()}
            onOpenSettings={onOpenSettings}
            open
            onClose={vi.fn()}
          />
        </WaitingGatesProvider>,
      );
    });

    expect(host.querySelector("aside")?.getAttribute("data-collapsed")).toBe("true");
    const settingsBtn = host.querySelector<HTMLButtonElement>('nav[aria-label="设置"] > button')!;
    act(() => { settingsBtn.click(); });
    expect(onOpenSettings).toHaveBeenCalledWith("roles");
  });
});
