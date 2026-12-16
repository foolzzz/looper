// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  clearAttachmentPreviewCache,
  deleteTaskAttachment,
  downloadTaskAttachment,
  fetchTaskAttachments,
  formatAttachmentTypeLabel,
  getCachedAttachmentPreview,
  isImageAttachment,
  notifyTaskAttachmentsChanged,
  rememberAttachmentPreview,
  subscribeTaskAttachmentsChanged,
  uploadTaskAttachment,
  type TaskAttachmentRecord,
} from "@/lib/api-task-attachments";

const SAMPLE_RECORD: TaskAttachmentRecord = {
  attachment_id: "att_abc123def456",
  filename: "screenshot.png",
  stored_name: "att_abc123def456-screenshot.png",
  relative_path: ".looper-attachments/att_abc123def456-screenshot.png",
  mime_type: "image/png",
  size_bytes: 2048,
  sha256: "a".repeat(64),
  created_at: "2026-10-16T00:00:00Z",
};

describe("api-task-attachments", () => {
  beforeEach(() => {
    clearAttachmentPreviewCache();
  });

  afterEach(() => {
    clearAttachmentPreviewCache();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("lists, uploads, and deletes task attachments using the V1 task_attachments endpoints", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      calls.push({ url: String(url), body });
      if (String(url) === "/api/v1/tasks/attachments_list") {
        return Response.json({
          status: "ok",
          result: {
            task_id: "t-1",
            kind: "ok",
            directory: ".looper-attachments",
            attachments: [SAMPLE_RECORD],
            reason: null,
          },
        });
      }
      if (String(url) === "/api/v1/tasks/attachment_upload") {
        return Response.json({
          status: "ok",
          result: { task_id: "t-1", attachment: SAMPLE_RECORD },
        });
      }
      if (String(url) === "/api/v1/tasks/attachment_delete") {
        return Response.json({
          status: "ok",
          result: { task_id: "t-1", attachment_id: SAMPLE_RECORD.attachment_id, deleted: true },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const listed = await fetchTaskAttachments("t-1");
    expect(listed.kind).toBe("ok");
    expect(listed.attachments).toEqual([SAMPLE_RECORD]);

    const uploaded = await uploadTaskAttachment("t-1", {
      filename: "screenshot.png",
      content_base64: "iVBORw0KGgo=",
      mime_type: "image/png",
    });
    expect(uploaded.attachment.attachment_id).toBe(SAMPLE_RECORD.attachment_id);

    rememberAttachmentPreview("t-1", SAMPLE_RECORD.attachment_id, "data:image/png;base64,iVBORw0KGgo=", "image/png");
    expect(getCachedAttachmentPreview("t-1", SAMPLE_RECORD.attachment_id)?.dataUrl).toContain("data:image/png;base64,");

    const deleted = await deleteTaskAttachment("t-1", SAMPLE_RECORD.attachment_id);
    expect(deleted).toEqual({ task_id: "t-1", attachment_id: SAMPLE_RECORD.attachment_id, deleted: true });
    expect(getCachedAttachmentPreview("t-1", SAMPLE_RECORD.attachment_id)).toBeNull();

    expect(calls).toEqual([
      { url: "/api/v1/tasks/attachments_list", body: { task_id: "t-1" } },
      {
        url: "/api/v1/tasks/attachment_upload",
        body: {
          task_id: "t-1",
          filename: "screenshot.png",
          content_base64: "iVBORw0KGgo=",
          mime_type: "image/png",
        },
      },
      {
        url: "/api/v1/tasks/attachment_delete",
        body: { task_id: "t-1", attachment_id: SAMPLE_RECORD.attachment_id },
      },
    ]);
  });

  it("formats attachment type labels, detects images, and broadcasts change events per task", () => {
    expect(isImageAttachment(SAMPLE_RECORD)).toBe(true);
    expect(isImageAttachment({ mime_type: "application/pdf", filename: "spec.pdf" })).toBe(false);
    expect(isImageAttachment({ mime_type: "application/octet-stream", filename: "diagram.webp" })).toBe(true);

    expect(formatAttachmentTypeLabel("image/jpeg", "photo.jpeg")).toBe("JPG");
    expect(formatAttachmentTypeLabel("application/pdf", "design.pdf")).toBe("PDF");
    expect(formatAttachmentTypeLabel("text/plain", "server.log")).toBe("LOG");
    expect(formatAttachmentTypeLabel("application/pdf", "untitled")).toBe("PDF");
    expect(formatAttachmentTypeLabel("application/octet-stream", "blob")).toBe("FILE");

    const onT1 = vi.fn();
    const onT2 = vi.fn();
    const unsub1 = subscribeTaskAttachmentsChanged("t-1", onT1);
    const unsub2 = subscribeTaskAttachmentsChanged("t-2", onT2);
    notifyTaskAttachmentsChanged("t-1");
    expect(onT1).toHaveBeenCalledTimes(1);
    expect(onT2).not.toHaveBeenCalled();
    unsub1();
    unsub2();
  });

  it("downloads cached images directly, falls back to file_read, and reports binary_too_large cleanly", async () => {
    const clicked: { href: string; download: string }[] = [];
    const origClick = HTMLAnchorElement.prototype.click;
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
      clicked.push({ href: this.href, download: this.download });
    });

    try {
      // Cached preview downloads without network roundtrip.
      rememberAttachmentPreview("t-1", SAMPLE_RECORD.attachment_id, "data:image/png;base64,iVBORw0KGgo=", "image/png");
      const cachedResult = await downloadTaskAttachment("t-1", SAMPLE_RECORD);
      expect(cachedResult).toEqual({ ok: true });
      expect(clicked).toHaveLength(1);
      expect(clicked[0].download).toBe("screenshot.png");

      // Uncached binary returns binary_too_large gracefully.
      clearAttachmentPreviewCache();
      vi.stubGlobal("fetch", vi.fn(async () => Response.json({
        status: "ok",
        result: {
          task_id: "t-1",
          kind: "ok",
          path: ".looper-attachments/att_pdf-doc.pdf",
          encoding: null,
          mime_type: "application/pdf",
          content: "",
          size: 4096,
          truncated: false,
          binary: true,
          sha256: "b".repeat(64),
          reason: null,
        },
      })));
      const pdfOutcome = await downloadTaskAttachment("t-1", {
        ...SAMPLE_RECORD,
        attachment_id: "att_pdf",
        filename: "doc.pdf",
        stored_name: "att_pdf-doc.pdf",
        relative_path: ".looper-attachments/att_pdf-doc.pdf",
        mime_type: "application/pdf",
      });
      expect(pdfOutcome).toEqual({ ok: false, reason: "binary_too_large" });
    } finally {
      HTMLAnchorElement.prototype.click = origClick;
    }
  });
});
