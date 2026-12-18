import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import { shouldSuppressForFocusedWindows } from "./notification-policy";
import {
  DEFAULT_POPOUT_HEIGHT,
  DEFAULT_POPOUT_WIDTH,
  MAX_POPOUT_KEY_LENGTH,
  MIN_POPOUT_HEIGHT,
  MIN_POPOUT_WIDTH,
  POPOUT_BOUNDS_MAX_ENTRIES,
  PopoutBoundsStore,
  PopoutRegistry,
  buildPopoutUrl,
  buildSpecialistPopoutHash,
  derivePopoutKeyFromHash,
  isSameOriginPopoutUrl,
  normalizePopoutKey,
} from "./popout-window-manager";
import type { DisplayWorkArea } from "./window-state";

const tempDirs: string[] = [];

function makeTempBoundsPath(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "looper-popout-bounds-"));
  tempDirs.push(dir);
  return path.join(dir, "popout-bounds.json");
}

afterEach(() => {
  while (tempDirs.length > 0) {
    fs.rmSync(tempDirs.pop()!, { recursive: true, force: true });
  }
});

describe("normalizePopoutKey", () => {
  it("preserves safe keys including gates, task:<id>, and preview:<id>", () => {
    expect(normalizePopoutKey("gates")).toBe("gates");
    expect(normalizePopoutKey("task:Task_42-alpha")).toBe("task:Task_42-alpha");
    expect(normalizePopoutKey("preview:t-99.v1")).toBe("preview:t-99.v1");
  });

  it("sanitizes unsafe characters, path traversal sequences, and enforces 80-char cap", () => {
    expect(normalizePopoutKey("  task:foo bar/baz?x=1  ")).toBe("task:foo-bar-baz-x-1");
    expect(normalizePopoutKey("../../../etc/passwd")).toBe("etc-passwd");
    expect(normalizePopoutKey("")).toBe("default");
    expect(normalizePopoutKey("   !!! :::   ")).toBe("default");

    const veryLong = `preview:${"a".repeat(120)}`;
    const normalized = normalizePopoutKey(veryLong);
    expect(normalized.length).toBeLessThanOrEqual(MAX_POPOUT_KEY_LENGTH);
    expect(normalized.startsWith("preview:")).toBe(true);
  });
});

describe("buildPopoutUrl", () => {
  it("normalizes hashes and sets popout=1 on valid http/https base URLs", () => {
    expect(buildPopoutUrl("http://127.0.0.1:8767", "work/view/gates")).toBe(
      "http://127.0.0.1:8767/?popout=1#work/view/gates",
    );
    expect(buildPopoutUrl("http://127.0.0.1:8767/#work", "#work/task/t-1?tab=preview")).toBe(
      "http://127.0.0.1:8767/?popout=1#work/task/t-1?tab=preview",
    );
    expect(buildPopoutUrl("https://looper.example.com/app/", "/#gates")).toBe(
      "https://looper.example.com/app/?popout=1#gates",
    );
    expect(buildPopoutUrl("http://127.0.0.1:8767", "")).toBe(
      "http://127.0.0.1:8767/?popout=1#work",
    );
    expect(buildPopoutUrl("http://127.0.0.1:8767", "http://127.0.0.1:8767/#tasks/t-7")).toBe(
      "http://127.0.0.1:8767/?popout=1#tasks/t-7",
    );
  });

  it("rejects invalid protocols, malformed URLs, and cross-origin targets", () => {
    expect(buildPopoutUrl("javascript:alert(1)", "gates")).toBeNull();
    expect(buildPopoutUrl("file:///etc/passwd", "gates")).toBeNull();
    expect(buildPopoutUrl("not-a-url", "gates")).toBeNull();
    expect(buildPopoutUrl("http://127.0.0.1:8767", "https://evil.example/#gates")).toBeNull();
    expect(buildPopoutUrl("http://127.0.0.1:8767", "//evil.example/#gates")).toBeNull();
    expect(buildPopoutUrl("http://127.0.0.1:8767", "javascript:alert(1)")).toBeNull();
  });
});

describe("isSameOriginPopoutUrl", () => {
  const origin = "http://127.0.0.1:8767";

  it("detects same-origin popout=1 URLs and derives routeHash and stable key", () => {
    expect(isSameOriginPopoutUrl("http://127.0.0.1:8767/?popout=1#work/view/gates", origin)).toEqual({
      routeHash: "#work/view/gates",
      key: "gates",
    });
    expect(isSameOriginPopoutUrl("http://127.0.0.1:8767/?popout=1#gates?state=open", origin)).toEqual({
      routeHash: "#gates?state=open",
      key: "gates",
    });
    expect(isSameOriginPopoutUrl("http://127.0.0.1:8767/?popout=1#work/task/task-42", origin)).toEqual({
      routeHash: "#work/task/task-42",
      key: "task:task-42",
    });
    expect(isSameOriginPopoutUrl("http://127.0.0.1:8767/?popout=1#tasks/task%209", origin)).toEqual({
      routeHash: "#tasks/task%209",
      key: "task:task-9",
    });
    expect(
      isSameOriginPopoutUrl("http://127.0.0.1:8767/?popout=1&popoutKey=preview:t-5#work/task/t-5", origin),
    ).toEqual({
      routeHash: "#work/task/t-5",
      key: "preview:t-5",
    });
  });

  it("derives distinct per-seat live worker keys and per-session digital employee keys", () => {
    expect(derivePopoutKeyFromHash("#work/task/task-42?liveWorker=backend@w1")).toBe(
      "worker:task-42:backend-w1",
    );
    expect(derivePopoutKeyFromHash("#work/task/task-42?liveWorker=frontend%40w2&tab=stream")).toBe(
      "worker:task-42:frontend-w2",
    );
    expect(derivePopoutKeyFromHash("#tasks/task-42?liveWorker=reviewer@r1")).toBe(
      "worker:task-42:reviewer-r1",
    );
    // Empty liveWorker falls back cleanly to task key
    expect(derivePopoutKeyFromHash("#work/task/task-42?liveWorker=")).toBe("task:task-42");
    expect(derivePopoutKeyFromHash("#tasks/task-42?tab=preview")).toBe("task:task-42");

    // Per-session Digital Employee pop-out keys
    expect(derivePopoutKeyFromHash("#work/manager/manager?session=task%3Aweb%3Atask-42")).toBe(
      "manager:manager:task:web:task-42",
    );
    expect(derivePopoutKeyFromHash("#work/manager/mgr-ops?session=op-991&view=chat")).toBe(
      "manager:mgr-ops:op-991",
    );
    // Manager route without session keeps existing segment key
    expect(derivePopoutKeyFromHash("#work/manager/mgr-ops")).toBe("work:manager:mgr-ops");
    expect(derivePopoutKeyFromHash("#work/manager/mgr-ops?session=")).toBe("work:manager:mgr-ops");

    // Same-origin popout URL integration
    expect(
      isSameOriginPopoutUrl(
        "http://127.0.0.1:8767/?popout=1#work/task/t-7?liveWorker=backend%40w1",
        origin,
      ),
    ).toEqual({
      routeHash: "#work/task/t-7?liveWorker=backend%40w1",
      key: "worker:t-7:backend-w1",
    });
    expect(
      isSameOriginPopoutUrl(
        "http://127.0.0.1:8767/?popout=1#work/manager/mgr-ops?session=task%3Aweb%3At-7",
        origin,
      ),
    ).toEqual({
      routeHash: "#work/manager/mgr-ops?session=task%3Aweb%3At-7",
      key: "manager:mgr-ops:task:web:t-7",
    });

    // Resident Specialist direct-chat pop-out keys (#work?specialist=<id>)
    expect(buildSpecialistPopoutHash("spec-backend")).toBe("#work?specialist=spec-backend");
    expect(buildSpecialistPopoutHash("spec-backend", "proj-1")).toBe(
      "#work?specialist=spec-backend&project=proj-1",
    );
    expect(derivePopoutKeyFromHash("#work?specialist=spec-backend")).toBe("specialist:spec-backend");
    expect(derivePopoutKeyFromHash("#work?specialist=spec-backend&project=proj-1")).toBe(
      "specialist:spec-backend",
    );
    expect(
      isSameOriginPopoutUrl(
        "http://127.0.0.1:8767/?popout=1#work?specialist=spec-backend&project=proj-1",
        origin,
      ),
    ).toEqual({
      routeHash: "#work?specialist=spec-backend&project=proj-1",
      key: "specialist:spec-backend",
    });
  });

  it("allows multiple Live Worker seats for the same task to tile side-by-side in PopoutRegistry", () => {
    const registry = new PopoutRegistry();
    const backendKey = derivePopoutKeyFromHash("#work/task/t-7?liveWorker=backend@w1");
    const frontendKey = derivePopoutKeyFromHash("#work/task/t-7?liveWorker=frontend@w2");
    const taskKey = derivePopoutKeyFromHash("#work/task/t-7");

    registry.register({
      windowId: 301,
      key: backendKey,
      routeHash: "#work/task/t-7?liveWorker=backend@w1",
    });
    registry.register({
      windowId: 302,
      key: frontendKey,
      routeHash: "#work/task/t-7?liveWorker=frontend@w2",
    });
    registry.register({
      windowId: 303,
      key: taskKey,
      routeHash: "#work/task/t-7",
    });

    expect(registry.size()).toBe(3);
    expect(registry.findByKey(backendKey)?.windowId).toBe(301);
    expect(registry.findByKey(frontendKey)?.windowId).toBe(302);
    expect(registry.findByKey(taskKey)?.windowId).toBe(303);
  });

  it("ignores external links, non-popout same-origin links, and non-HTTP(S) schemes", () => {
    expect(isSameOriginPopoutUrl("https://github.com/foolzzz/looper?popout=1#gates", origin)).toBeNull();
    expect(isSameOriginPopoutUrl("http://127.0.0.1:9999/?popout=1#gates", origin)).toBeNull();
    expect(isSameOriginPopoutUrl("http://127.0.0.1:8767/#work/view/gates", origin)).toBeNull();
    expect(isSameOriginPopoutUrl("http://127.0.0.1:8767/?popout=0#gates", origin)).toBeNull();
    expect(isSameOriginPopoutUrl("javascript:alert(1)", origin)).toBeNull();
    expect(isSameOriginPopoutUrl("not-a-url", origin)).toBeNull();
  });
});

describe("PopoutBoundsStore", () => {
  const laptopDisplay: DisplayWorkArea = { x: 0, y: 25, width: 1512, height: 957 };
  const externalDisplay: DisplayWorkArea = { x: 1512, y: 0, width: 2560, height: 1415 };

  it("returns clamped defaults when no saved bounds exist", () => {
    const store = new PopoutBoundsStore(makeTempBoundsPath());
    expect(store.has("gates")).toBe(false);
    expect(store.get("gates", [laptopDisplay])).toEqual({
      width: DEFAULT_POPOUT_WIDTH,
      height: DEFAULT_POPOUT_HEIGHT,
    });
  });

  it("persists per-key bounds atomically with 0600 permissions and clamps across disconnected displays", () => {
    const filePath = makeTempBoundsPath();
    const store1 = new PopoutBoundsStore(filePath);
    store1.set("gates", { x: 1800, y: 120, width: 1200, height: 860 });
    store1.set("preview:t-1", { x: 80, y: 60, width: 300, height: 200 });

    const stat = fs.statSync(filePath);
    expect(stat.mode & 0o077).toBe(0);

    const store2 = new PopoutBoundsStore(filePath);
    expect(store2.has("gates")).toBe(true);
    // Visible on dual-monitor setup
    expect(store2.get("gates", [laptopDisplay, externalDisplay])).toEqual({
      x: 1800,
      y: 120,
      width: 1200,
      height: 860,
    });
    // External display disconnected -> safely clamped back onto laptop workArea
    const clamped = store2.get("gates", [laptopDisplay]);
    expect(clamped.x).toBeGreaterThanOrEqual(laptopDisplay.x);
    expect(clamped.y).toBeGreaterThanOrEqual(laptopDisplay.y);
    expect(clamped.x! + clamped.width).toBeLessThanOrEqual(laptopDisplay.x + laptopDisplay.width);
    expect(clamped.y! + clamped.height).toBeLessThanOrEqual(laptopDisplay.y + laptopDisplay.height);

    // Undersized bounds are raised to minimum dimensions
    expect(store2.get("preview:t-1", [laptopDisplay])).toEqual({
      x: 80,
      y: 60,
      width: MIN_POPOUT_WIDTH,
      height: MIN_POPOUT_HEIGHT,
    });
  });

  it("enforces LRU cap of 32 entries and promotes recently accessed keys", () => {
    let clock = 1_000;
    const filePath = makeTempBoundsPath();
    const store = new PopoutBoundsStore(filePath, { now: () => (clock += 10) });

    for (let i = 0; i < POPOUT_BOUNDS_MAX_ENTRIES; i += 1) {
      store.set(`task:${i}`, { x: 100 + i, y: 80, width: 900, height: 700 });
    }
    expect(store.size()).toBe(POPOUT_BOUNDS_MAX_ENTRIES);

    // Touch task:0 so it becomes MRU; task:1 should now be evicted next
    store.get("task:0", [laptopDisplay]);
    store.set("task:new", { x: 200, y: 120, width: 960, height: 720 });

    expect(store.size()).toBe(POPOUT_BOUNDS_MAX_ENTRIES);
    expect(store.has("task:0")).toBe(true);
    expect(store.has("task:1")).toBe(false);
    expect(store.has("task:new")).toBe(true);

    // Reload from disk verifies persistence kept exact LRU cap
    const reloaded = new PopoutBoundsStore(filePath);
    expect(reloaded.size()).toBe(POPOUT_BOUNDS_MAX_ENTRIES);
    expect(reloaded.has("task:new")).toBe(true);
    expect(reloaded.has("task:1")).toBe(false);

    // Delete removes entry and persists
    expect(reloaded.delete("task:new")).toBe(true);
    expect(reloaded.delete("task:missing")).toBe(false);
    expect(new PopoutBoundsStore(filePath).has("task:new")).toBe(false);
  });

  it("recovers gracefully from corrupt JSON on disk", () => {
    const filePath = makeTempBoundsPath();
    fs.writeFileSync(filePath, "{corrupt-json", "utf8");
    const store = new PopoutBoundsStore(filePath);
    expect(store.size()).toBe(0);
    expect(store.get("gates", [laptopDisplay])).toEqual({
      width: DEFAULT_POPOUT_WIDTH,
      height: DEFAULT_POPOUT_HEIGHT,
    });
  });
});

describe("PopoutRegistry", () => {
  it("tracks open pop-outs by normalized key, deduplicates, and updates lifecycle state", () => {
    const registry = new PopoutRegistry();
    const entry = registry.register({
      windowId: 101,
      key: "gates",
      routeHash: "work/view/gates",
      focused: true,
      visible: true,
    });
    expect(entry).toEqual({
      windowId: 101,
      key: "gates",
      routeHash: "#work/view/gates",
      focused: true,
      visible: true,
    });

    expect(registry.findByKey("gates")?.windowId).toBe(101);
    expect(registry.findByWindowId(101)?.key).toBe("gates");

    registry.register({
      windowId: 102,
      key: "preview:t-42",
      routeHash: "#tasks/t-42",
      focused: false,
      visible: true,
    });
    expect(registry.size()).toBe(2);
    expect(registry.getFocusedHashes()).toEqual(["#work/view/gates"]);

    registry.updateFocus(101, false);
    registry.updateFocus(102, true);
    registry.updateRouteHash(102, "tasks/t-99");
    expect(registry.getFocusedHashes()).toEqual(["#tasks/t-99"]);

    // Hidden window is excluded even if focused flag was stale
    registry.updateVisibility(102, false);
    expect(registry.getFocusedHashes()).toEqual([]);
    expect(registry.getFocusedWindows()).toEqual([]);

    registry.unregisterByWindowId(102);
    expect(registry.findByKey("preview:t-42")).toBeNull();
    expect(registry.size()).toBe(1);
  });

  it("integrates with shouldSuppressForFocusedWindows to prevent duplicate OS notifications", () => {
    const registry = new PopoutRegistry();
    registry.register({
      windowId: 201,
      key: "gates",
      routeHash: "#gates",
      focused: true,
      visible: true,
    });

    // Main window is unfocused on #settings, but pop-out window is focused on #gates
    const windows = [
      { focused: false, url: "http://127.0.0.1:8767/#settings" },
      ...registry.getFocusedWindows(),
    ];

    expect(
      shouldSuppressForFocusedWindows({
        windows,
        eventKind: "gate",
        targetHash: "#tasks/t-123",
        systemIdleSeconds: 10,
      }),
    ).toBe(true);

    // Once pop-out blurs, notifications are delivered again
    registry.updateFocus(201, false);
    expect(
      shouldSuppressForFocusedWindows({
        windows: [
          { focused: false, url: "http://127.0.0.1:8767/#settings" },
          ...registry.getFocusedWindows(),
        ],
        eventKind: "gate",
        targetHash: "#tasks/t-123",
        systemIdleSeconds: 10,
      }),
    ).toBe(false);
  });
});
