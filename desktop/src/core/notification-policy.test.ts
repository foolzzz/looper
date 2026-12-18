import { describe, expect, it } from "vitest";
import {
  DEFAULT_COALESCE_WINDOW_MS,
  NotificationCoalescer,
  extractHashFromUrl,
  getPresenceSnapshot,
  isOperatorAway,
  parseRouteHash,
  shouldAutoAckUnread,
  shouldSuppressDesktopNotification,
  shouldSuppressForFocusedWindows,
} from "./notification-policy";

describe("notification-policy", () => {
  it("parses #work, #gates, and #tasks/<id> routes cleanly from hashes or full URLs", () => {
    expect(extractHashFromUrl("http://127.0.0.1:8767/#tasks/t-42?tab=gates")).toBe("#tasks/t-42?tab=gates");
    expect(parseRouteHash("#work")).toEqual({ section: "work" });
    expect(parseRouteHash("#work/task/t-1")).toEqual({ section: "work" });
    expect(parseRouteHash("#/gates?state=open")).toEqual({ section: "gates" });
    expect(parseRouteHash("http://127.0.0.1:8767/#tasks/task%20123/steps")).toEqual({
      section: "task",
      taskId: "task 123",
    });
    expect(parseRouteHash("")).toBeNull();
  });

  it("never suppresses notifications when no Looper window is focused", () => {
    for (const eventKind of ["gate", "task", "attention", "chat", "generic"] as const) {
      expect(
        shouldSuppressDesktopNotification({
          windowFocused: false,
          activeHash: "#gates",
          eventKind,
          targetHash: "#gates",
          systemIdleSeconds: 5,
        }),
      ).toBe(false);
    }
  });

  it("suppresses non-urgent chat, task, and attention popups completely when actively focused (< 60s idle)", () => {
    for (const eventKind of ["chat", "task", "attention"] as const) {
      expect(
        shouldSuppressDesktopNotification({
          windowFocused: true,
          activeHash: "#settings",
          eventKind,
          targetHash: "#tasks/t-99",
          systemIdleSeconds: 12,
        }),
      ).toBe(true);

      // Default omitted systemIdleSeconds behaves as 0s (active)
      expect(
        shouldSuppressDesktopNotification({
          windowFocused: true,
          activeHash: "#tasks/t-other",
          eventKind,
          targetHash: "#tasks/t-99",
        }),
      ).toBe(true);
    }
  });

  it("suppresses gate popups when actively viewing #work, #gates, or matching #tasks/<id>, but delivers on other routes", () => {
    expect(
      shouldSuppressDesktopNotification({
        windowFocused: true,
        activeHash: "#work",
        eventKind: "gate",
        targetHash: "#tasks/t-99",
        systemIdleSeconds: 10,
      }),
    ).toBe(true);

    expect(
      shouldSuppressDesktopNotification({
        windowFocused: true,
        activeHash: "#gates",
        eventKind: "gate",
        targetHash: "#tasks/t-99",
        systemIdleSeconds: 10,
      }),
    ).toBe(true);

    expect(
      shouldSuppressDesktopNotification({
        windowFocused: true,
        activeHash: "#tasks/t-99",
        eventKind: "gate",
        targetHash: "#tasks/t-99",
        systemIdleSeconds: 10,
      }),
    ).toBe(true);

    // Viewing a different task or #settings should NOT suppress an urgent gate
    expect(
      shouldSuppressDesktopNotification({
        windowFocused: true,
        activeHash: "#tasks/t-other",
        eventKind: "gate",
        targetHash: "#tasks/t-99",
        systemIdleSeconds: 10,
      }),
    ).toBe(false);

    expect(
      shouldSuppressDesktopNotification({
        windowFocused: true,
        activeHash: "#settings",
        eventKind: "gate",
        targetHash: "#gates",
        systemIdleSeconds: 10,
      }),
    ).toBe(false);
  });

  it("delivers urgent gate and task alerts promptly when operator is away from desk (idle >= 180s)", () => {
    expect(
      shouldSuppressDesktopNotification({
        windowFocused: true,
        activeHash: "#work",
        eventKind: "gate",
        targetHash: "#gates",
        systemIdleSeconds: 180,
      }),
    ).toBe(false);

    expect(
      shouldSuppressDesktopNotification({
        windowFocused: true,
        activeHash: "#tasks/t-7",
        eventKind: "task",
        targetHash: "#tasks/t-7",
        systemIdleSeconds: 240,
      }),
    ).toBe(false);

    expect(
      shouldSuppressForFocusedWindows({
        windows: [{ focused: true, url: "http://127.0.0.1:8767/#work" }],
        eventKind: "gate",
        targetHash: "#gates",
        systemIdleSeconds: 300,
      }),
    ).toBe(false);
  });

  it("uses route-scoped suppression in the semi-idle band (60s..179s)", () => {
    expect(
      shouldSuppressDesktopNotification({
        windowFocused: true,
        activeHash: "#settings",
        eventKind: "attention",
        targetHash: "#work",
        systemIdleSeconds: 90,
      }),
    ).toBe(false);

    expect(
      shouldSuppressDesktopNotification({
        windowFocused: true,
        activeHash: "#work",
        eventKind: "attention",
        targetHash: "#work",
        systemIdleSeconds: 90,
      }),
    ).toBe(true);

    expect(
      shouldSuppressForFocusedWindows({
        windows: [{ focused: true, url: "http://127.0.0.1:8767/#tasks/t-8" }],
        eventKind: "task",
        targetHash: "#tasks/t-7",
        systemIdleSeconds: 120,
      }),
    ).toBe(false);

    expect(
      shouldSuppressForFocusedWindows({
        windows: [
          { focused: false, url: "http://127.0.0.1:8767/#settings" },
          { focused: true, url: "http://127.0.0.1:8767/#tasks/t-7" },
        ],
        eventKind: "task",
        targetHash: "#tasks/t-7",
        systemIdleSeconds: 120,
      }),
    ).toBe(true);
  });

  it("coalesces burst events per eventKind within the 15s window and re-opens after expiry", () => {
    let clock = 1_000_000;
    const coalescer = new NotificationCoalescer({ now: () => clock });
    expect(DEFAULT_COALESCE_WINDOW_MS).toBe(15_000);

    // First task event allowed
    const first = coalescer.check("task");
    expect(first).toEqual({
      allow: true,
      suppressedCount: 0,
      burstCount: 1,
      remainingMs: 15_000,
    });

    // Repeated task events inside 15s window are coalesced
    clock += 3_000;
    expect(coalescer.check("task")).toEqual({
      allow: false,
      suppressedCount: 1,
      burstCount: 2,
      remainingMs: 12_000,
    });

    clock += 4_000;
    expect(coalescer.check("task")).toEqual({
      allow: false,
      suppressedCount: 2,
      burstCount: 3,
      remainingMs: 8_000,
    });
    expect(coalescer.getSuppressedCount("task")).toBe(2);

    // Independent eventKind (gate) is not blocked by task burst
    expect(coalescer.check("gate").allow).toBe(true);
    expect(coalescer.check("gate").allow).toBe(false);

    // Once 15s window elapses, next task notification is allowed again
    clock += 8_000;
    expect(coalescer.getSuppressedCount("task")).toBe(0);
    expect(coalescer.check("task")).toEqual({
      allow: true,
      suppressedCount: 0,
      burstCount: 1,
      remainingMs: 15_000,
    });

    // Manual reset clears bucket immediately
    coalescer.reset("task");
    expect(coalescer.check("task").allow).toBe(true);
  });

  it("computes presence snapshots and guards auto-ack unread clearing when hidden, unfocused, or away", () => {
    expect(isOperatorAway(0)).toBe(false);
    expect(isOperatorAway(179)).toBe(false);
    expect(isOperatorAway(180)).toBe(true);

    expect(getPresenceSnapshot(12)).toEqual({ idleSeconds: 12, away: false, active: true });
    expect(getPresenceSnapshot(90)).toEqual({ idleSeconds: 90, away: false, active: false });
    expect(getPresenceSnapshot(200)).toEqual({ idleSeconds: 200, away: true, active: false });
    expect(getPresenceSnapshot(5, { lockedOrSuspended: true })).toEqual({
      idleSeconds: 5,
      away: true,
      active: false,
    });

    expect(shouldAutoAckUnread({ documentVisible: true, windowFocused: true, away: false })).toBe(true);
    expect(shouldAutoAckUnread({ documentVisible: false, windowFocused: true, away: false })).toBe(false);
    expect(shouldAutoAckUnread({ documentVisible: true, windowFocused: false, away: false })).toBe(false);
    expect(shouldAutoAckUnread({ documentVisible: true, windowFocused: true, away: true })).toBe(false);
  });
});
