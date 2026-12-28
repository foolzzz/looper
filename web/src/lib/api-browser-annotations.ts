import { callV1, type V1PendingConfirmation } from "@/lib/v1";

export type AnnotationSelectionMode = "element" | "region";
export type AnnotationSeverity = "bug" | "ux" | "copy" | "question";
export type AnnotationStatus = "open" | "consumed" | "dismissed";
export type AnnotationDelivery = "steer" | "interrupt" | "queue";
export type AnnotationDeliveryChannel = "live_worker" | "session_queue" | "none";

export interface AnnotationViewportRect {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface PageAnnotation {
  annotation_id: string;
  tab_id: string;
  worktree_key: string;
  session_key: string | null;
  selection_mode: AnnotationSelectionMode;
  page_url: string;
  page_title: string;
  css_selector: string;
  ax_role: string;
  ax_name: string;
  snapshot_ref: string | null;
  element_text_excerpt: string;
  viewport_rect: Record<string, unknown>;
  crop_screenshot_path: string;
  severity: AnnotationSeverity;
  comment_text: string;
  status: AnnotationStatus;
  created_by: string;
  consumed_by_session: string | null;
  consumed_by_dispatch: string | null;
  consumed_at: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface AnnotationCreateRequest {
  tab_id: string;
  worktree_key: string;
  page_url: string;
  comment_text: string;
  session_key?: string | null;
  selection_mode?: AnnotationSelectionMode;
  page_title?: string;
  css_selector?: string;
  ax_role?: string;
  ax_name?: string;
  snapshot_ref?: string | null;
  element_text_excerpt?: string;
  viewport_rect?: AnnotationViewportRect | Record<string, unknown>;
  crop_screenshot_base64?: string | null;
  crop_screenshot_path?: string | null;
  severity?: AnnotationSeverity;
}

export interface AnnotationListRequest {
  tab_id?: string | null;
  worktree_key?: string | null;
  session_key?: string | null;
  status?: AnnotationStatus | null;
  limit?: number;
}

export interface AnnotationUpdateRequest {
  annotation_id: string;
  comment_text?: string | null;
  severity?: AnnotationSeverity | null;
  status?: "dismissed" | null;
}

export interface AnnotationInjectRequest {
  annotation_ids?: string[];
  tab_id?: string | null;
  worktree_key?: string | null;
  session_key?: string | null;
  task_id?: string | null;
  dispatch_id?: string | null;
  delivery?: AnnotationDelivery;
}

export interface AnnotationInjectResult {
  injected_count: number;
  annotation_ids: string[];
  delivery_channel: AnnotationDeliveryChannel;
  target_dispatch_id: string | null;
  target_task_id: string | null;
  target_session_key: string | null;
  consumed_at: string | null;
  message_preview: string;
}

export interface AnnotationUpdatedSseEvent {
  action?: "created" | "updated" | "injected";
  worktree_key?: string;
  tab_id?: string;
  annotation_ids?: string[];
  status?: AnnotationStatus;
  delivery_channel?: AnnotationDeliveryChannel;
  target_dispatch_id?: string | null;
  consumed_at?: string | null;
}

function isPendingConfirmation(value: unknown): value is V1PendingConfirmation {
  return Boolean(
    value &&
      typeof value === "object" &&
      (value as { status?: unknown }).status === "needs_confirmation",
  );
}

export async function createPageAnnotation(
  req: AnnotationCreateRequest,
  signal?: AbortSignal,
): Promise<PageAnnotation> {
  const res = await callV1<{ annotation: PageAnnotation }>(
    "/api/v1/browser/annotation_create",
    req as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    throw new Error(res.impact || "Confirmation required");
  }
  return res.annotation;
}

export async function listPageAnnotations(
  req: AnnotationListRequest,
  signal?: AbortSignal,
): Promise<PageAnnotation[]> {
  const res = await callV1<{ annotations?: PageAnnotation[] }>(
    "/api/v1/browser/annotation_list",
    req as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    return [];
  }
  return res.annotations ?? [];
}

export async function updatePageAnnotation(
  req: AnnotationUpdateRequest,
  signal?: AbortSignal,
): Promise<PageAnnotation> {
  const res = await callV1<{ annotation: PageAnnotation }>(
    "/api/v1/browser/annotation_update",
    req as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    throw new Error(res.impact || "Confirmation required");
  }
  return res.annotation;
}

export async function injectPageAnnotations(
  req: AnnotationInjectRequest,
  signal?: AbortSignal,
): Promise<AnnotationInjectResult> {
  const res = await callV1<AnnotationInjectResult>(
    "/api/v1/browser/annotation_inject",
    req as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    throw new Error(res.impact || "Confirmation required");
  }
  return res;
}
