// @vitest-environment happy-dom
import { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import {
  WORKBENCH_FOCUS_PANE_EVENT,
  WorkbenchFourPaneShell,
} from "@/components/workbench-four-pane-shell";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function StatefulPane({ id }: { id: string }) {
  const [text, setText] = useState("");
  return (
    <div data-stateful-pane={id}>
      <input
        data-pane-input={id}
        value={text}
        onChange={(e) => setText(e.target.value)}
      />
    </div>
  );
}

describe("WorkbenchFourPaneShell", () => {
  let host: HTMLDivElement;

  beforeEach(() => {
    window.localStorage.clear();
    host = document.createElement("div");
    document.body.appendChild(host);
  });

  afterEach(() => {
    host.remove();
  });

  it("keeps visited panes mounted (keep-alive) across single/split/4-pane switches without losing state", async () => {
    const root = createRoot(host);

    await act(async () => {
      root.render(
        <WorkbenchFourPaneShell
          worktreeKey="wt_keepalive"
          branch="codex/demo"
          changedFileCount={4}
          openCommentCount={2}
          activeWorkerCount={3}
          prCiStatus={{ label: "CI Passing", tone: "success" }}
          renderChat={() => <StatefulPane id="chat" />}
          renderDiff={() => <StatefulPane id="diff" />}
          renderTerminal={() => <StatefulPane id="terminal" />}
          renderBrowser={() => <StatefulPane id="browser" />}
        />,
      );
    });

    // Header badges rendered
    expect(host.querySelector("[data-workbench-branch]")?.textContent).toContain("codex/demo");
    expect(host.querySelector("[data-workbench-changed-files]")?.textContent).toContain("4");
    expect(host.querySelector("[data-workbench-worker-count]")?.textContent).toContain("3");
    expect(host.querySelector("[data-workbench-pr-ci]")?.textContent).toContain("CI Passing");

    // Type into chat input
    const chatInput = host.querySelector<HTMLInputElement>("[data-pane-input='chat']")!;
    expect(chatInput).not.toBeNull();
    act(() => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
      setter.call(chatInput, "unsent draft");
      chatInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(chatInput.value).toBe("unsent draft");

    // Switch to 4-pane grid
    const gridBtn = host.querySelector<HTMLButtonElement>("[data-workbench-layout-btn='grid-4']")!;
    act(() => {
      gridBtn.click();
    });
    expect(host.querySelectorAll("[data-workbench-pane]")).toHaveLength(4);

    // Switch to single mode focused on diff via custom Desktop IPC event
    act(() => {
      window.dispatchEvent(
        new CustomEvent(WORKBENCH_FOCUS_PANE_EVENT, {
          detail: { pane: "diff", layout: "single" },
        }),
      );
    });
    expect(host.querySelector("[data-workbench-pane='diff']")?.getAttribute("data-workbench-pane-visible")).toBe("true");
    expect(host.querySelector("[data-workbench-pane='chat']")?.getAttribute("data-workbench-pane-visible")).toBe("false");

    // Chat input DOM node is STILL mounted and retains its state!
    const chatInputAfter = host.querySelector<HTMLInputElement>("[data-pane-input='chat']");
    expect(chatInputAfter).toBe(chatInput);
    expect(chatInputAfter?.value).toBe("unsent draft");

    act(() => root.unmount());
  });
});
