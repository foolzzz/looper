// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { PageAnnotationDrawer } from "@/components/page-annotation-drawer";
import {
  PageAnnotationComposer,
  type PageAnnotationDraft,
  WebFrameAnnotationCanvas,
} from "@/components/page-annotation-overlay";
import type { PageAnnotation } from "@/lib/api-browser-annotations";
import { applyLocale } from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

afterEach(() => {
  vi.restoreAllMocks();
});

describe("PageAnnotationOverlay & PageAnnotationDrawer", () => {
  it("renders cropped preview, expandable CSS selector, severity pills, and submits Save & Save+Send", async () => {
    applyLocale("zh");
    const onSaveOnly = vi.fn();
    const onSaveAndSend = vi.fn();
    const onCancel = vi.fn();
    const longSelector =
      "main > section.checkout-panel > div.summary-row > button[data-testid='primary-checkout-submit-action']";
    const draft: PageAnnotationDraft = {
      selectionMode: "element",
      cssSelector: longSelector,
      axRole: "button",
      axName: "提交订单",
      elementTextExcerpt: "提交订单",
      viewportRect: { x: 24, y: 40, width: 140, height: 42 },
      pageUrl: "http://localhost:3000/checkout",
      pageTitle: "Checkout",
      cropDataUrl: "data:image/png;base64,iVBORw0KGgo=",
    };

    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    try {
      await act(async () => {
        root.render(
          <PageAnnotationComposer
            draft={draft}
            onSaveOnly={onSaveOnly}
            onSaveAndSend={onSaveAndSend}
            onCancel={onCancel}
          />,
        );
      });

      expect(host.querySelector("[data-annotation-crop-preview]")?.getAttribute("src")).toBe(
        "data:image/png;base64,iVBORw0KGgo=",
      );
      const selectorEl = host.querySelector("[data-annotation-css-selector]")!;
      expect(selectorEl.className).toContain("truncate");
      const expandBtn = host.querySelector('button[aria-label="展开选择器"]') as HTMLButtonElement;
      await act(async () => {
        expandBtn.click();
      });
      expect(selectorEl.className).toContain("break-all");

      // Select severity "bug".
      const bugBtn = host.querySelector('[data-severity-option="bug"]') as HTMLButtonElement;
      await act(async () => {
        bugBtn.click();
      });

      // Type comment.
      const textarea = host.querySelector("textarea") as HTMLTextAreaElement;
      await act(async () => {
        const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
        setter.call(textarea, "按钮和右侧价格没有对齐");
        textarea.dispatchEvent(new Event("input", { bubbles: true }));
      });

      // Click Save & Send to Worker.
      const sendBtn = host.querySelector("[data-annotation-save-and-send]") as HTMLButtonElement;
      await act(async () => {
        sendBtn.click();
      });
      expect(onSaveAndSend).toHaveBeenCalledWith({
        commentText: "按钮和右侧价格没有对齐",
        severity: "bug",
      });

      // Click Save only.
      const saveBtn = host.querySelector("[data-annotation-save-only]") as HTMLButtonElement;
      await act(async () => {
        saveBtn.click();
      });
      expect(onSaveOnly).toHaveBeenCalledWith({
        commentText: "按钮和右侧价格没有对齐",
        severity: "bug",
      });
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });

  it("supports Web fallback point and region selection on the frame canvas", async () => {
    applyLocale("en");
    const picked: PageAnnotationDraft[] = [];
    const img = document.createElement("img");
    const imgRef = { current: img };

    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    try {
      await act(async () => {
        root.render(
          <WebFrameAnnotationCanvas
            active
            mode="region"
            imgRef={imgRef}
            pageUrl="http://localhost:3000/preview"
            pageTitle="Preview"
            onPicked={(d) => picked.push(d)}
            onCancel={() => {}}
          />,
        );
      });

      const canvas = host.querySelector("[data-web-annotation-canvas]") as HTMLDivElement;
      expect(canvas).not.toBeNull();
      vi.spyOn(canvas, "getBoundingClientRect").mockReturnValue({
        left: 0,
        top: 0,
        width: 800,
        height: 600,
        right: 800,
        bottom: 600,
        x: 0,
        y: 0,
        toJSON: () => ({}),
      });

      await act(async () => {
        canvas.dispatchEvent(new MouseEvent("mousedown", { clientX: 100, clientY: 80, bubbles: true }));
      });
      await act(async () => {
        canvas.dispatchEvent(new MouseEvent("mousemove", { clientX: 260, clientY: 160, bubbles: true }));
      });
      expect(host.querySelector("[data-web-annotation-drag-box]")).not.toBeNull();

      await act(async () => {
        canvas.dispatchEvent(new MouseEvent("mouseup", { clientX: 260, clientY: 160, bubbles: true }));
      });
      expect(picked).toHaveLength(1);
      expect(picked[0].selectionMode).toBe("region");
      expect(picked[0].viewportRect).toEqual({ x: 100, y: 80, width: 160, height: 80 });
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });

  it("filters annotations by status, supports single/bulk inject and dismiss, and shows delivery channel badges", async () => {
    applyLocale("en");
    const onInjectOne = vi.fn();
    const onInjectAllOpen = vi.fn();
    const onDismissOne = vi.fn();

    const base: Omit<PageAnnotation, "annotation_id" | "status" | "comment_text"> = {
      tab_id: "ebt_01",
      worktree_key: "wt-1",
      session_key: "sess-1",
      selection_mode: "element",
      page_url: "http://localhost:3000",
      page_title: "Home",
      css_selector: "#cta",
      ax_role: "button",
      ax_name: "Start",
      snapshot_ref: null,
      element_text_excerpt: "Start",
      viewport_rect: { x: 10, y: 10, width: 80, height: 32 },
      crop_screenshot_path: "",
      severity: "ux",
      created_by: "operator",
      consumed_by_session: null,
      consumed_by_dispatch: null,
      consumed_at: null,
      created_at: "2026-12-28T10:00:00Z",
      updated_at: "2026-12-28T10:00:00Z",
    };

    const annotations: PageAnnotation[] = [
      { ...base, annotation_id: "bta_open_1", status: "open", comment_text: "Increase button padding" },
      {
        ...base,
        annotation_id: "bta_sent_1",
        status: "consumed",
        comment_text: "Fix header contrast",
        consumed_by_dispatch: "lw_99",
        consumed_at: "2026-12-28T10:05:00Z",
      },
      { ...base, annotation_id: "bta_dim_1", status: "dismissed", comment_text: "Old note" },
    ];

    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    try {
      await act(async () => {
        root.render(
          <PageAnnotationDrawer
            open
            annotations={annotations}
            onClose={() => {}}
            onInjectOne={onInjectOne}
            onInjectAllOpen={onInjectAllOpen}
            onDismissOne={onDismissOne}
          />,
        );
      });

      expect(host.querySelector('[data-annotation-item="bta_open_1"]')).not.toBeNull();
      expect(host.querySelector('[data-annotation-item="bta_sent_1"]')).toBeNull();

      await act(async () => {
        (host.querySelector('[data-annotation-send="bta_open_1"]') as HTMLButtonElement).click();
      });
      expect(onInjectOne).toHaveBeenCalledWith("bta_open_1");

      await act(async () => {
        (host.querySelector("[data-annotation-inject-all]") as HTMLButtonElement).click();
      });
      expect(onInjectAllOpen).toHaveBeenCalledTimes(1);

      await act(async () => {
        (host.querySelector('[data-annotation-dismiss="bta_open_1"]') as HTMLButtonElement).click();
      });
      expect(onDismissOne).toHaveBeenCalledWith("bta_open_1");

      // Switch to Sent tab and verify Live Worker badge.
      await act(async () => {
        (host.querySelector('[data-annotation-filter="consumed"]') as HTMLButtonElement).click();
      });
      expect(host.querySelector('[data-annotation-item="bta_sent_1"]')).not.toBeNull();
      expect(host.textContent).toContain("Live Worker");
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });
});
