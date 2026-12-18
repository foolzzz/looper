import { useEffect, useState } from "react";

export interface DesktopBridgeContext {
  isDesktop: true;
  isLocalServer: boolean;
  serverId: string;
  serverName: string;
}

export interface DesktopWorktreeApp {
  id: string;
  label: string;
}

export interface DesktopPresenceSnapshot {
  idleSeconds: number;
  away: boolean;
  active?: boolean;
}

export interface LooperDesktopBridge {
  isDesktop: true;
  getContext(): Promise<DesktopBridgeContext>;
  getPresence?(): Promise<DesktopPresenceSnapshot>;
  onPresenceChange?(cb: (snapshot: DesktopPresenceSnapshot) => void): () => void;
  setStreamingActive?(active: boolean): Promise<void>;
  listApps(): Promise<DesktopWorktreeApp[]>;
  openPath(dirPath: string, appId?: string): Promise<{ ok: boolean; error?: string }>;
  setTheme?(preference: "dark" | "light" | "system"): Promise<void>;
  setLocale?(locale: "zh" | "en"): Promise<void>;
}

declare global {
  interface Window {
    looperDesktop?: LooperDesktopBridge;
  }
}

export interface DesktopLocalOpener {
  apps: DesktopWorktreeApp[];
  openPath(dirPath: string, appId?: string): Promise<{ ok: boolean; error?: string }>;
}

/**
 * Progressive enhancement hook for `Looper Desktop`: returns installed local editors/terminals
 * strictly when running inside `Looper.app` attached to the local Looper server.
 * Always returns `null` in standard web browsers or when connected to a remote server.
 */
export function useDesktopLocalOpener(): DesktopLocalOpener | null {
  const [opener, setOpener] = useState<DesktopLocalOpener | null>(null);

  useEffect(() => {
    const bridge = typeof window !== "undefined" ? window.looperDesktop : undefined;
    if (!bridge || !bridge.isDesktop) {
      setOpener(null);
      return;
    }
    let cancelled = false;
    Promise.all([bridge.getContext(), bridge.listApps()])
      .then(([ctx, apps]) => {
        if (cancelled) return;
        if (ctx?.isLocalServer && Array.isArray(apps) && apps.length > 0) {
          setOpener({
            apps,
            openPath: (dirPath, appId) => bridge.openPath(dirPath, appId),
          });
        } else {
          setOpener(null);
        }
      })
      .catch(() => {
        if (!cancelled) setOpener(null);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  return opener;
}
