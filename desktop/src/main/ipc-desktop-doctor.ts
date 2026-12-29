import type { IpcMain } from "electron";
import {
  type DesktopAgentActionResult,
  type DesktopDoctorReport,
  type DesktopPermissionRequestResult,
  type DesktopServiceManager,
  resolveSystemSettingsUrl,
} from "../core/desktop-service-manager";

export interface RegisterDesktopDoctorIpcDeps {
  ipcMain: Pick<IpcMain, "handle">;
  getActiveServer: () => { kind: string };
  desktopServiceManager: Pick<DesktopServiceManager, "doctor" | "installAgent" | "restart"> &
    Partial<Pick<DesktopServiceManager, "requestPermissions">>;
  openExternal: (url: string) => Promise<void>;
  onServiceRunningChange?: (running: boolean) => void;
}

const LOCAL_ONLY_ERROR = "Desktop service is only available on the Local Looper server";

export function registerDesktopDoctorIpc(deps: RegisterDesktopDoctorIpcDeps): void {
  const { ipcMain, getActiveServer, desktopServiceManager, openExternal, onServiceRunningChange } = deps;

  ipcMain.handle("looper-desktop:desktop-service-doctor", async (): Promise<DesktopDoctorReport> => {
    if (getActiveServer().kind !== "local") {
      return { ok: false, checks: [], remediation: [], error: LOCAL_ONLY_ERROR };
    }
    const report = await desktopServiceManager.doctor();
    const ipcCheck = report.checks.find((item) => item.id === "socket_ipc");
    if (ipcCheck) {
      onServiceRunningChange?.(ipcCheck.ok);
    }
    return report;
  });

  ipcMain.handle("looper-desktop:desktop-service-install-agent", async (): Promise<DesktopAgentActionResult> => {
    if (getActiveServer().kind !== "local") {
      return { ok: false, error: LOCAL_ONLY_ERROR };
    }
    const res = await desktopServiceManager.installAgent();
    if (res.loaded === true) {
      onServiceRunningChange?.(true);
    }
    return res;
  });

  ipcMain.handle("looper-desktop:desktop-service-restart", async (): Promise<DesktopAgentActionResult> => {
    if (getActiveServer().kind !== "local") {
      return { ok: false, error: LOCAL_ONLY_ERROR };
    }
    const res = await desktopServiceManager.restart();
    if (typeof res.ready === "boolean") {
      onServiceRunningChange?.(res.ready);
    }
    return res;
  });

  ipcMain.handle(
    "looper-desktop:desktop-service-request-permissions",
    async (): Promise<DesktopPermissionRequestResult> => {
      if (getActiveServer().kind !== "local") {
        return { ok: false, error: LOCAL_ONLY_ERROR };
      }
      if (typeof desktopServiceManager.requestPermissions !== "function") {
        return { ok: false, error: "request_permissions_unavailable" };
      }
      return desktopServiceManager.requestPermissions();
    },
  );

  ipcMain.handle(
    "looper-desktop:desktop-service-open-system-settings",
    async (_event, pane: unknown): Promise<{ ok: boolean; error?: string }> => {
      if (getActiveServer().kind !== "local") {
        return { ok: false, error: LOCAL_ONLY_ERROR };
      }
      if (typeof pane !== "string") {
        return { ok: false, error: "unsupported_settings_pane" };
      }
      const targetUrl = resolveSystemSettingsUrl(pane);
      if (!targetUrl) {
        return { ok: false, error: "unsupported_settings_pane" };
      }
      try {
        await openExternal(targetUrl);
        return { ok: true };
      } catch (err) {
        return {
          ok: false,
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );
}
