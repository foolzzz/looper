// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  ComposerAutocomplete,
  computeComposerSuggestions,
  getSlashCommands,
  inferMentionCategory,
  type ComposerMentionItem,
} from "@/components/composer-autocomplete";
import { applyLocale, LOCALE_STORAGE_KEY } from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

beforeEach(() => {
  window.localStorage.removeItem(LOCALE_STORAGE_KEY);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  window.localStorage.removeItem(LOCALE_STORAGE_KEY);
  vi.clearAllMocks();
});

describe("ComposerAutocomplete & computeComposerSuggestions", () => {
  it("exposes expanded Manager and Task slash commands and preserves exact-match non-interception", () => {
    const managerAll = computeComposerSuggestions("/", 1, "manager", []);
    expect(managerAll?.items.map((i) => i.label)).toEqual([
      "/new",
      "/status",
      "/stop",
      "/brainstorm",
      "/squad",
      "/fork",
      "/archive",
      "/playbook",
      "/gates",
    ]);

    const taskAll = computeComposerSuggestions("/", 1, "task", []);
    expect(taskAll?.items.map((i) => i.label)).toEqual([
      "/stop",
      "/done",
      "/pause",
      "/steer",
      "/autofix",
      "/diff",
      "/room",
    ]);

    // Exact commands must return null so Enter submits directly.
    for (const cmd of ["/new", "/status", "/stop", "/brainstorm", "/squad", "/fork", "/archive", "/playbook", "/gates"]) {
      expect(computeComposerSuggestions(cmd, cmd.length, "manager", [])).toBeNull();
    }
    for (const cmd of ["/stop", "/done", "/pause", "/steer", "/autofix", "/diff", "/room"]) {
      expect(computeComposerSuggestions(cmd, cmd.length, "task", [])).toBeNull();
    }
  });

  it("supports prefix and fuzzy search over label, Chinese/English descriptions, and keywords", () => {
    // Prefix matches stay precise and backwards compatible.
    expect(computeComposerSuggestions("/st", 3, "manager", [])?.items.map((i) => i.label)).toEqual([
      "/status",
      "/stop",
    ]);
    expect(computeComposerSuggestions("/sq", 3, "manager", [])?.items.map((i) => i.label)).toEqual([
      "/squad",
    ]);

    // Chinese & English fuzzy keywords match `/brainstorm`.
    expect(computeComposerSuggestions("/脑", 2, "manager", [])?.items.map((i) => i.label)).toContain("/brainstorm");
    expect(computeComposerSuggestions("/round", 6, "manager", [])?.items.map((i) => i.label)).toContain("/brainstorm");
    expect(computeComposerSuggestions("/审批", 3, "manager", [])?.items.map((i) => i.label)).toContain("/gates");
    expect(computeComposerSuggestions("/手册", 3, "manager", [])?.items.map((i) => i.label)).toContain("/playbook");

    // Task mode fuzzy search.
    expect(computeComposerSuggestions("/fix", 4, "task", [])?.items.map((i) => i.label)).toEqual(["/autofix"]);
    expect(computeComposerSuggestions("/纠偏", 3, "task", [])?.items.map((i) => i.label)).toEqual(["/steer"]);
    expect(computeComposerSuggestions("/协作", 3, "task", [])?.items.map((i) => i.label)).toEqual(["/room"]);
  });

  it("returns bilingual command descriptions via stored locale or explicit locale parameter", () => {
    const zhCmds = getSlashCommands("manager", "zh");
    const enCmds = getSlashCommands("manager", "en");
    expect(zhCmds.find((c) => c.label === "/brainstorm")?.description).toBe("发起多模型脑爆圆桌");
    expect(enCmds.find((c) => c.label === "/brainstorm")?.description).toBe("Start multi-model brainstorm");

    applyLocale("en");
    const enResult = computeComposerSuggestions("/sq", 3, "manager", []);
    expect(enResult?.items[0].description).toBe("Quick Squad multi-role team");

    const enTask = computeComposerSuggestions("/st", 3, "task", []);
    expect(enTask?.items.map((i) => i.description)).toEqual([
      "Stop current task turn",
      "Steer running agent mid-turn",
    ]);
  });

  it("auto-infers mention categories when omitted and respects explicit categories and keywords", () => {
    const mentions: ComposerMentionItem[] = [
      { id: "r1", label: "planner", insertText: "@planner", description: "Plan steps" },
      { id: "r2", label: "worker", insertText: "@worker", description: "Execute code" },
      { id: "r3", label: "reviewer", insertText: "@reviewer", description: "Audit changes" },
      { id: "pb1", label: "playbook:incident-triage", insertText: "@playbook:incident-triage", description: "Runbook", keywords: ["oncall"] },
      { id: "f1", label: "src/app.ts", insertText: "@src/app.ts", description: "Entry file" },
      { id: "f2", label: "README.md", insertText: "@README.md", description: "Documentation" },
      { id: "p1", label: "Beta", insertText: "@Beta", description: "/repo/beta" },
      { id: "t1", category: "task", label: "task-42", insertText: "@task-42", description: "Fix latency" },
    ];

    expect(inferMentionCategory(mentions[0])).toBe("role");
    expect(inferMentionCategory(mentions[1])).toBe("role");
    expect(inferMentionCategory(mentions[2])).toBe("role");
    expect(inferMentionCategory(mentions[3])).toBe("playbook");
    expect(inferMentionCategory(mentions[4])).toBe("file");
    expect(inferMentionCategory(mentions[5])).toBe("file");
    // Description containing "/" must not misclassify a project mention as a file.
    expect(inferMentionCategory(mentions[6])).toBe("project");
    // Explicit category wins.
    expect(inferMentionCategory(mentions[7])).toBe("task");

    const byKeyword = computeComposerSuggestions("运行 @oncall", 10, "manager", mentions);
    expect(byKeyword?.items).toHaveLength(1);
    expect(byKeyword?.items[0].category).toBe("playbook");
    expect(byKeyword?.items[0].label).toBe("@playbook:incident-triage");
  });

  it("renders category-specific icons, bilingual keyboard hints, and fires selection callbacks", async () => {
    const onHover = vi.fn();
    const onSelect = vi.fn();
    const items = [
      ...getSlashCommands("manager", "zh").slice(0, 1),
      ...(computeComposerSuggestions("@", 1, "manager", [
        { id: "r1", label: "reviewer", insertText: "@reviewer", description: "Code reviewer" },
        { id: "pb1", label: "playbook:deploy", insertText: "@playbook:deploy", description: "Release checklist" },
        { id: "f1", label: "web/src/main.tsx", insertText: "@web/src/main.tsx", description: "Web entry" },
        { id: "p1", label: "Alpha", insertText: "@Alpha", description: "Main project" },
      ])?.items ?? []),
    ];

    await act(async () => {
      root.render(
        <ComposerAutocomplete items={items} activeIndex={0} onHover={onHover} onSelect={onSelect} />,
      );
    });

    expect(host.textContent).toContain("↑↓ 选择 · Tab/Enter 补全 · Esc 关闭");
    expect(host.querySelector('[data-icon="command"]')).not.toBeNull();
    expect(host.querySelector('[data-icon="role"]')).not.toBeNull();
    expect(host.querySelector('[data-icon="playbook"]')).not.toBeNull();
    expect(host.querySelector('[data-icon="file"]')).not.toBeNull();
    expect(host.querySelector('[data-icon="project"]')).not.toBeNull();

    const options = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')];
    expect(options).toHaveLength(5);

    await act(async () => {
      options[2].dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true }));
    });
    expect(onSelect).toHaveBeenCalledWith(items[2]);

    // Switching locale to English updates the shortcut hint header and built-in slash description live.
    await act(async () => {
      applyLocale("en");
    });
    expect(host.textContent).toContain("↑↓ Navigate · Tab/Enter Complete · Esc Close");
    expect(host.textContent).toContain("Reset session & start new");
  });
});
