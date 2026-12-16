export interface OpenPopoutOptions {
  key: string;
  routeHash: string;
  title?: string;
}

interface DesktopPopoutBridge {
  openPopout?: (payload: {
    key: string;
    routeHash: string;
    title?: string;
  }) => Promise<{ ok: boolean; reused?: boolean; error?: string }>;
}

function cleanPopoutHash(raw: string): string {
  const cleaned = (raw ?? "").replace(/[\r\n]/g, "").trim().replace(/^[/#]+/, "");
  return cleaned || "work";
}

/**
 * Return true when the current page is already running inside a pop-out window (`?popout=1`).
 */
export function isPopoutWindow(): boolean {
  if (typeof window === "undefined") {
    return false;
  }
  try {
    return new URLSearchParams(window.location.search).get("popout") === "1";
  } catch {
    return false;
  }
}

/**
 * Open a Looper route in a dedicated pop-out window.
 * Uses the Electron desktop bridge (`window.looperDesktop.openPopout`) when available,
 * and falls back to `window.open` in standard web browsers.
 */
export async function openPopoutWindow({
  key,
  routeHash,
  title,
}: OpenPopoutOptions): Promise<boolean> {
  if (typeof window === "undefined") {
    return false;
  }

  const cleanHash = cleanPopoutHash(routeHash);
  const desktopBridge = (
    window as unknown as {
      looperDesktop?: DesktopPopoutBridge;
    }
  ).looperDesktop;

  if (typeof desktopBridge?.openPopout === "function") {
    try {
      const result = await desktopBridge.openPopout({
        key,
        routeHash: `#${cleanHash}`,
        ...(title ? { title } : {}),
      });
      return Boolean(result?.ok);
    } catch {
      return false;
    }
  }

  if (typeof window.open !== "function") {
    return false;
  }

  try {
    const pathname = window.location.pathname || "/";
    window.open(
      `${pathname}?popout=1#${cleanHash}`,
      key,
      "noopener,width=1080,height=820",
    );
    return true;
  } catch {
    return false;
  }
}
