import { describe, expect, it } from "vitest";
import {
  extractHashFromUrl,
  parseRouteHash,
  shouldSuppressDesktopNotification,
  shouldSuppressForFocusedWindows,
} from "./notification-policy";

describe("notification-policy", () => {
  it("parses #work, #gates, and #tasks/<id> routes cleanly from hashes or full URLs", () => {
    expect(extractHashFromUrl("http://127.0.0.1:8767/#tasks/t-42?tab=gates")).toBe("#tasks/t-42?tab=gates");
    expect(parseRouteHash("#work")).toEqual({ section: "work" });
    expect(parseRouteHash("#/gates?state=open")).toEqual({ section: "gates" });
    expect(parseRouteHash("http://127.0.0.1:8767/#tasks/task%20123/steps")).toEqual({
      section: "task",
      taskId: "task 123",
    });
    expect(parseRouteHash("")).toBeNull();
  });

  it("never suppresses notifications when no Looper window is focused", () => {
    expect(
      shouldSuppressDesktopNotification({
        windowFocused: false,
        activeHash: "#gates",
        eventKind: "gate",
        targetHash: "#gates",
      }),
    ).toBe(false);
  });

  it("suppresses gate notifications when focused window is on #gates or matching #tasks/<id>", () => {
    expect(
      shouldSuppressDesktopNotification({
        windowFocused: true,
        activeHash: "#gates",
        eventKind: "gate",
        targetHash: "#tasks/t-99",
      }),
    ).toBe(true);

    expect(
      shouldSuppressDesktopNotification({
        windowFocused: true,
        activeHash: "#tasks/t-99",
        eventKind: "gate",
        targetHash: "#tasks/t-99",
      }),
    ).toBe(true);

    // Viewing a different task should NOT suppress a gate for t-99
    expect(
      shouldSuppressDesktopNotification({
        windowFocused: true,
        activeHash: "#tasks/t-other",
        eventKind: "gate",
        targetHash: "#tasks/t-99",
      }),
    ).toBe(false);
  });

  it("suppresses attention notifications when focused on #work or #gates, but not #settings", () => {
    expect(
      shouldSuppressDesktopNotification({
        windowFocused: true,
        activeHash: "#work",
        eventKind: "attention",
        targetHash: "#work",
      }),
    ).toBe(true);

    expect(
      shouldSuppressDesktopNotification({
        windowFocused: true,
        activeHash: "#gates",
        eventKind: "attention",
      }),
    ).toBe(true);

    expect(
      shouldSuppressDesktopNotification({
        windowFocused: true,
        activeHash: "#settings",
        eventKind: "attention",
        targetHash: "#work",
      }),
    ).toBe(false);
  });

  it("checks across multiple windows including pop-out windows", () => {
    expect(
      shouldSuppressForFocusedWindows({
        windows: [
          { focused: false, url: "http://127.0.0.1:8767/#settings" },
          { focused: true, url: "http://127.0.0.1:8767/#tasks/t-7" },
        ],
        eventKind: "task",
        targetHash: "#tasks/t-7",
      }),
    ).toBe(true);

    expect(
      shouldSuppressForFocusedWindows({
        windows: [
          { focused: true, url: "http://127.0.0.1:8767/#tasks/t-8" },
        ],
        eventKind: "task",
        targetHash: "#tasks/t-7",
      }),
    ).toBe(false);
  });
});
