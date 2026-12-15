// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Sidebar, type Page } from "@/components/sidebar";
import { WaitingGatesProvider } from "@/lib/use-waiting-gates";
import { fetchGates, fetchOverview, type GateList } from "@/lib/api";
import { intentsSettingsGet } from "@/lib/api-leads";

vi.mock("@/lib/api", async (original) => ({
  ...await original<typeof import("@/lib/api")>(),
  fetchGates: vi.fn(),
  fetchOverview: vi.fn(),
}));
vi.mock("@/lib/api-leads", () => ({ intentsSettingsGet: vi.fn() }));
vi.mock("@/components/sign-out", () => ({ SignOut: () => null }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const gates = (waiting: number): GateList => ({
  gates: [], total: 0, limit: 1, offset: 0, next_cursor: null, has_more: false,
  counts: { open: waiting, waiting_user: waiting, waiting_planner: 0, closed: 0, all: waiting },
});

let root: Root;
let host: HTMLElement;
const onNavigate = vi.fn();

let activePage: Page = "gates";

async function render() {
  await act(async () => {
    root.render(
      <WaitingGatesProvider>
        <Sidebar
          activePage={activePage}
          activeSettingsPage={null}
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
const gatesButton = () => [...host.querySelectorAll("nav button")].find((b) => b.textContent?.includes("User Gates"))!;

beforeEach(() => {
  vi.useFakeTimers();
  window.localStorage.clear();
  vi.mocked(fetchGates).mockResolvedValue(gates(2));
  vi.mocked(intentsSettingsGet).mockResolvedValue({ enabled: false, subscriptions: [] });
  onNavigate.mockClear();
  vi.mocked(fetchOverview).mockResolvedValue({} as never);
  activePage = "gates";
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
  it("keeps high-level nav items and omits Tasks, Ledger, Schedules, and Projects", async () => {
    await render();
    const labels = [...host.querySelectorAll("nav")[0].querySelectorAll("button")].map((b) => b.textContent ?? "");
    expect(labels.map((l) => l.replace(/\d+$/, "").trim())).toEqual([
      "Work 工作台",
      "User Gates",
      "Dashboard",
      "Message stream",
      "Memory 记忆",
    ]);
    expect(labels.some((label) => label.includes("Tasks"))).toBe(false);
    expect(labels.some((label) => label.includes("Ledger"))).toBe(false);
    expect(labels.some((label) => label.includes("Schedules"))).toBe(false);
    expect(labels.some((label) => label.includes("Runs"))).toBe(false);
    expect(labels.some((label) => label.includes("Intents"))).toBe(false);
    expect(host.querySelector('section[aria-label="Projects"]')).toBeNull();
    expect(gatesButton().className).toContain("text-primary");
    act(() => (gatesButton() as HTMLButtonElement).click());
    expect(onNavigate).toHaveBeenCalledWith("gates");
  });

  it.each(["work", "tasks", "ledger", "schedules"] as const)(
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

  it("shows the waiting count as a badge", async () => {
    await render();
    expect(host.querySelector('[aria-label="2 gates waiting for you"]')?.textContent).toBe("2");
  });

  it("uses the singular for one", async () => {
    vi.mocked(fetchGates).mockResolvedValue(gates(1));
    await render();
    expect(host.querySelector('[aria-label="1 gate waiting for you"]')?.textContent).toBe("1");
  });

  it("caps the badge at 99+", async () => {
    vi.mocked(fetchGates).mockResolvedValue(gates(150));
    await render();
    expect(host.querySelector('[aria-label="150 gates waiting for you"]')?.textContent).toBe("99+");
  });

  it("shows no badge for 0", async () => {
    vi.mocked(fetchGates).mockResolvedValue(gates(0));
    await render();
    expect(host.querySelector('[aria-label$="waiting for you"]')).toBeNull();
  });

  it("shows no badge when the fetch fails", async () => {
    vi.mocked(fetchGates).mockRejectedValue(new Error("down"));
    await render();
    expect(host.querySelector('[aria-label$="waiting for you"]')).toBeNull();
  });

  it("polls every 10 s, reloads on the gates event and stops after unmount", async () => {
    await render();
    expect(fetchGates).toHaveBeenCalledWith({ state: "open", waitingOn: "user", limit: 1 });
    expect(fetchGates).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(fetchGates).toHaveBeenCalledTimes(2);
    await act(async () => { window.dispatchEvent(new Event("looper:gates-changed")); });
    expect(fetchGates).toHaveBeenCalledTimes(3);
    act(() => root.unmount());
    await vi.advanceTimersByTimeAsync(30_000);
    window.dispatchEvent(new Event("looper:gates-changed"));
    expect(fetchGates).toHaveBeenCalledTimes(3);
    root = createRoot(host);
  });
});

describe("Sidebar Intents item", () => {
  it("appears only when intent recognition is on, and opens that page", async () => {
    await render();
    expect(host.textContent).not.toContain("Intents");
    vi.mocked(intentsSettingsGet).mockResolvedValue({ enabled: true, subscriptions: [] });
    act(() => root.unmount());
    root = createRoot(host);
    await render();
    const button = [...host.querySelectorAll("nav button")].find((item) => item.textContent?.includes("Intents"))!;
    expect(button.textContent).toContain("意图");
    act(() => (button as HTMLButtonElement).click());
    expect(onNavigate).toHaveBeenCalledWith("intents");
  });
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

describe("Sidebar Memory item", () => {
  it("is always listed after the Message stream and opens its page", async () => {
    await render();
    const labels = [...host.querySelectorAll("nav")[0].querySelectorAll("button")].map((b) => b.textContent ?? "");
    expect(labels.findIndex((l) => l.includes("Memory"))).toBe(labels.findIndex((l) => l.includes("Message stream")) + 1);
    const button = [...host.querySelectorAll("nav button")].find((item) => item.textContent?.includes("Memory"))!;
    act(() => (button as HTMLButtonElement).click());
    expect(onNavigate).toHaveBeenCalledWith("memory");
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

    // Clicking expand writes "false" and stays expanded on Work.
    await act(async () => { collapseButton()!.click(); });
    expect(window.localStorage.getItem("looper.sidebar.collapsed")).toBe("false");
    expect(aside.getAttribute("data-collapsed")).toBeNull();
    expect(aside.className).not.toContain("lg:w-12");

    // Remount on Work still honors explicit "false".
    act(() => root.unmount());
    root = createRoot(host);
    await render();
    expect(host.querySelector("aside")?.getAttribute("data-collapsed")).toBeNull();
  });

  it("collapses to a 48px icon-only rail via button or Cmd/Ctrl+B, remembers state, and keeps badges/labels", async () => {
    activePage = "gates";
    await render();

    const aside = host.querySelector("aside")!;
    expect(aside.getAttribute("data-collapsed")).toBeNull();
    expect(aside.className).toContain("w-56");
    expect(aside.className).not.toContain("lg:w-12");
    expect(collapseButton()?.getAttribute("aria-label")).toBe("Collapse sidebar");
    expect(collapseButton()?.getAttribute("aria-expanded")).toBe("true");

    await act(async () => { collapseButton()!.click(); });
    expect(window.localStorage.getItem("looper.sidebar.collapsed")).toBe("true");
    expect(aside.getAttribute("data-collapsed")).toBe("true");
    expect(aside.className).toContain("lg:w-12");
    expect(collapseButton()?.getAttribute("aria-label")).toBe("Expand sidebar");
    expect(collapseButton()?.getAttribute("aria-expanded")).toBe("false");

    const navButtons = [...host.querySelectorAll("nav")[0].querySelectorAll("button")];
    expect(navButtons.length).toBe(5);
    for (const button of navButtons) {
      expect(button.getAttribute("title")).toBeTruthy();
      expect(button.getAttribute("aria-label")).toBeTruthy();
      expect(button.disabled).toBe(false);
      expect(button.tabIndex).toBeGreaterThanOrEqual(0);
      expect(button.className).toContain("focus-visible:ring-ring");
      const textSpan = button.querySelector("span");
      expect(textSpan?.className).toContain("lg:hidden");
    }
    const gatesBtn = navButtons.find((b) => b.getAttribute("title") === "User Gates")!;
    expect(gatesBtn.getAttribute("aria-current")).toBe("page");
    expect(gatesBtn.querySelector('[aria-label="2 gates waiting for you"]')?.textContent).toBe("2");
    expect(gatesBtn.querySelector('[aria-label="2 gates waiting for you"]')?.className).toContain("lg:absolute");

    const settingsButton = host.querySelector<HTMLButtonElement>('nav[aria-label="Settings"] > button')!;
    expect(settingsButton.getAttribute("title")).toBe("Settings");
    expect(settingsButton.getAttribute("aria-label")).toBe("Settings");

    // Ctrl+B / Cmd+B toggles back to expanded.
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
    activePage = "dashboard";
    await render();
    const aside = host.querySelector("aside")!;
    const handle = resizeHandle()!;
    expect(handle).not.toBeNull();
    expect(aside.getAttribute("data-sidebar-width")).toBe("224");

    // Drag wider to 280px.
    await act(async () => {
      handle.dispatchEvent(new PointerEvent("pointerdown", { clientX: 224, button: 0, pointerId: 1, bubbles: true }));
      handle.dispatchEvent(new PointerEvent("pointermove", { clientX: 280, button: 0, pointerId: 1, bubbles: true }));
      handle.dispatchEvent(new PointerEvent("pointerup", { clientX: 280, button: 0, pointerId: 1, bubbles: true }));
    });
    expect(aside.getAttribute("data-sidebar-width")).toBe("280");
    expect(window.localStorage.getItem("looper.sidebar.width")).toBe("280");

    // Clamps to max 300px.
    await act(async () => {
      handle.dispatchEvent(new PointerEvent("pointerdown", { clientX: 280, button: 0, pointerId: 2, bubbles: true }));
      handle.dispatchEvent(new PointerEvent("pointermove", { clientX: 500, button: 0, pointerId: 2, bubbles: true }));
      handle.dispatchEvent(new PointerEvent("pointerup", { clientX: 500, button: 0, pointerId: 2, bubbles: true }));
    });
    expect(aside.getAttribute("data-sidebar-width")).toBe("300");
    expect(window.localStorage.getItem("looper.sidebar.width")).toBe("300");

    // Dragging below 112px collapses to the 48px icon rail.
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
            activePage="dashboard"
            activeSettingsPage={null}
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
            activePage="dashboard"
            activeSettingsPage={null}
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
    const closeBtn = host.querySelector<HTMLButtonElement>('button[aria-label="Close navigation"]')!;
    expect(closeBtn.className).toContain("lg:hidden");
    act(() => { closeBtn.click(); });
    expect(onClose).toHaveBeenCalledOnce();
    expect(collapseButton()?.className).toContain("hidden");
    expect(collapseButton()?.className).toContain("lg:flex");
  });
});
