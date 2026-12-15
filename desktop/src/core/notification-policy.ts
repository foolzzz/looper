export type DesktopNotificationEventKind = "gate" | "attention" | "task" | "chat" | "generic";

export interface NotificationSuppressionInput {
  windowFocused: boolean;
  activeHash: string | null | undefined;
  eventKind: DesktopNotificationEventKind;
  targetHash?: string | null;
}

export type ParsedRoute =
  | { section: "work" }
  | { section: "gates" }
  | { section: "task"; taskId: string }
  | { section: "other"; raw: string };

/**
 * Extract the route hash portion from either a full URL (`http://.../#gates`) or a bare hash (`#gates`).
 */
export function extractHashFromUrl(urlOrHash: string | null | undefined): string {
  if (!urlOrHash) return "";
  const trimmed = urlOrHash.trim();
  if (!trimmed) return "";

  if (trimmed.startsWith("#")) {
    return trimmed;
  }
  if (/^[a-zA-Z][a-zA-Z\d+\-.]*:\/\//.test(trimmed)) {
    try {
      return new URL(trimmed).hash || "";
    } catch {
      const idx = trimmed.indexOf("#");
      return idx >= 0 ? trimmed.slice(idx) : "";
    }
  }
  return `#${trimmed.replace(/^\/+/, "")}`;
}

function safeDecode(segment: string): string {
  try {
    return decodeURIComponent(segment);
  } catch {
    return segment;
  }
}

export function parseRouteHash(raw: string | null | undefined): ParsedRoute | null {
  const hash = extractHashFromUrl(raw);
  if (!hash) return null;

  const withoutPrefix = hash.replace(/^#\/?/, "");
  const pathOnly = withoutPrefix.split(/[?]/, 1)[0].replace(/\/+$/, "");
  if (!pathOnly) return null;

  const segments = pathOnly.split("/").filter(Boolean);
  if (segments.length === 0) return null;

  const head = segments[0].toLowerCase();
  if (head === "work") {
    return { section: "work" };
  }
  if (head === "gates") {
    return { section: "gates" };
  }
  if (head === "tasks" && segments.length >= 2) {
    const taskId = safeDecode(segments[1]).trim();
    if (taskId) {
      return { section: "task", taskId };
    }
  }

  return { section: "other", raw: pathOnly.toLowerCase() };
}

/**
 * Decide whether an OS desktop notification popup should be suppressed because
 * the operator already has a focused Looper window viewing the relevant route.
 */
export function shouldSuppressDesktopNotification(input: NotificationSuppressionInput): boolean {
  if (!input.windowFocused) {
    return false;
  }

  const active = parseRouteHash(input.activeHash);
  if (!active) {
    return false;
  }
  const target = parseRouteHash(input.targetHash);

  // Exact match on a specific task route (#tasks/<id>)
  if (target?.section === "task") {
    if (active.section === "task" && active.taskId === target.taskId) {
      return true;
    }
    // A pending gate for a specific task is also visible on the #gates queue.
    if (input.eventKind === "gate" && active.section === "gates") {
      return true;
    }
    return false;
  }

  if (target?.section === "gates" || input.eventKind === "gate") {
    return active.section === "gates" || active.section === "work";
  }

  if (target?.section === "work" || input.eventKind === "attention") {
    return active.section === "work" || active.section === "gates";
  }

  if (input.eventKind === "chat") {
    return active.section === "work";
  }

  if (target?.section === "other") {
    return active.section === "other" && active.raw === target.raw;
  }

  return false;
}

export function shouldSuppressForFocusedWindows(params: {
  windows: Array<{ focused: boolean; url?: string | null; hash?: string | null }>;
  eventKind: DesktopNotificationEventKind;
  targetHash?: string | null;
}): boolean {
  for (const win of params.windows) {
    if (!win.focused) continue;
    const activeHash = win.hash ?? extractHashFromUrl(win.url);
    if (
      shouldSuppressDesktopNotification({
        windowFocused: true,
        activeHash,
        eventKind: params.eventKind,
        targetHash: params.targetHash,
      })
    ) {
      return true;
    }
  }
  return false;
}
