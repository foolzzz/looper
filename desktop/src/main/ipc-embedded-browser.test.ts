import http from "node:http";
import type { IpcMain, WebContents } from "electron";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  EmbeddedBrowserManager,
  type ManagedHostWindow,
  type ManagedPartitionSession,
  type ManagedWebContentsView,
} from "../core/embedded-browser-manager";
import { registerEmbeddedBrowserIpc } from "./ipc-embedded-browser";

const servers: http.Server[] = [];

async function startMockServer(
  handler: http.RequestListener,
): Promise<{ url: string; server: http.Server }> {
  const server = http.createServer(handler);
  servers.push(server);
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", () => resolve()));
  const addr = server.address();
  if (!addr || typeof addr === "string") {
    throw new Error("Expected numeric listen port");
  }
  return { url: `http://127.0.0.1:${addr.port}`, server };
}

function readJsonBody(req: http.IncomingMessage): Promise<Record<string, unknown>> {
  return new Promise((resolve) => {
    const chunks: Buffer[] = [];
    req.on("data", (c: Buffer | string) => chunks.push(typeof c === "string" ? Buffer.from(c) : c));
    req.on("end", () => {
      try {
        resolve(JSON.parse(Buffer.concat(chunks).toString("utf8")) as Record<string, unknown>);
      } catch {
        resolve({});
      }
    });
  });
}

function createFakeManager(options?: { failLoadUrl?: boolean; onTeardown?: (forwardId: string) => void }) {
  const hostWindow: ManagedHostWindow = {
    isDestroyed: () => false,
    contentView: {
      addChildView: () => {},
      removeChildView: () => {},
    },
  };
  const session: ManagedPartitionSession = {
    cookies: {
      set: async () => {},
      get: async () => [],
      remove: async () => {},
    },
    setPermissionRequestHandler: () => {},
  };
  return new EmbeddedBrowserManager({
    getHostWindow: () => hostWindow,
    getSessionForPartition: () => session,
    onRemotePreviewTeardown: (meta) => options?.onTeardown?.(meta.forwardId),
    createView: (): ManagedWebContentsView => {
      let closed = false;
      let currentUrl = "";
      return {
        setBounds: () => {},
        setVisible: () => {},
        webContents: {
          isDestroyed: () => closed,
          close: () => {
            closed = true;
          },
          loadURL: async (u) => {
            if (options?.failLoadUrl) {
              throw new Error("loadURL failed");
            }
            currentUrl = u;
          },
          reload: () => {},
          getURL: () => currentUrl,
          getTitle: () => "Remote Dev Preview",
          setWindowOpenHandler: () => {},
          on: () => {},
        },
      };
    },
  });
}

afterEach(async () => {
  while (servers.length > 0) {
    const srv = servers.pop()!;
    await new Promise<void>((resolve) => srv.close(() => resolve()));
  }
});

describe("ipc-embedded-browser remote devbox port-forward preview", () => {
  it("starts SSH port forward, opens loopback Embedded Browser tab, and stops forward cleanly", async () => {
    const stoppedIds: string[] = [];
    const { url } = await startMockServer(async (req, res) => {
      const body = await readJsonBody(req);
      res.writeHead(200, { "Content-Type": "application/json" });
      if (req.url === "/api/v1/remote_worktree/port_forward_start") {
        res.end(
          JSON.stringify({
            status: "ok",
            result: {
              forward_id: "fwd-e2e-1",
              host_id: body.host_id,
              remote_port: body.remote_port,
              local_port: 49201,
              local_url: "http://127.0.0.1:49201",
            },
          }),
        );
        return;
      }
      if (req.url === "/api/v1/remote_worktree/port_forward_stop") {
        stoppedIds.push(String(body.forward_id || ""));
        res.end(
          JSON.stringify({
            status: "ok",
            result: { forward_id: body.forward_id, stopped: true },
          }),
        );
      }
    });

    const handlers = new Map<string, (event: { sender: WebContents }, ...args: unknown[]) => unknown>();
    const fakeIpcMain: Pick<IpcMain, "handle"> = {
      handle: (channel, listener) => {
        handlers.set(channel, listener as (event: { sender: WebContents }, ...args: unknown[]) => unknown);
      },
    };
    const authorizedSender = { id: 1 } as WebContents;
    const teardownSpy = vi.fn();
    const manager = createFakeManager({ onTeardown: teardownSpy });

    registerEmbeddedBrowserIpc({
      ipcMain: fakeIpcMain,
      isAuthorizedWorkspaceSender: (s) => s === authorizedSender,
      isLocalServer: () => true,
      getManager: () => manager,
      ensureManager: () => manager,
      resolveRuntimeRoot: () => "/tmp",
      getActiveServerAuthParams: async () => ({ baseUrl: url, bearerToken: "tok" }),
    });

    const opened = (await handlers.get("looper-desktop:browser-open-remote-preview")!(
      { sender: authorizedSender },
      {
        worktreeKey: "wt-1",
        hostId: "devbox-a",
        remotePort: 5173,
        taskId: "task-1",
        remoteHostLabel: "Devbox A",
      },
    )) as { ok: boolean; tab?: { tabId: string; url: string; remotePreview?: { forwardId: string } } };

    expect(opened.ok).toBe(true);
    expect(opened.tab?.url).toBe("http://127.0.0.1:49201/");
    expect(opened.tab?.remotePreview?.forwardId).toBe("fwd-e2e-1");

    const stopRes = (await handlers.get("looper-desktop:browser-stop-remote-preview")!(
      { sender: authorizedSender },
      "fwd-e2e-1",
    )) as { ok: boolean; stopped: boolean; tabClosed: boolean };

    expect(stopRes).toEqual({ ok: true, stopped: true, tabClosed: true });
    expect(teardownSpy).toHaveBeenCalledWith("fwd-e2e-1");
    expect(stoppedIds).toContain("fwd-e2e-1");
    expect(manager.listTabs()).toHaveLength(0);
  });

  it("rolls back remote port forward if Embedded Browser openTab rejects (fail closed)", async () => {
    const stoppedIds: string[] = [];
    const { url } = await startMockServer(async (req, res) => {
      const body = await readJsonBody(req);
      res.writeHead(200, { "Content-Type": "application/json" });
      if (req.url === "/api/v1/remote_worktree/port_forward_start") {
        res.end(
          JSON.stringify({
            status: "ok",
            result: {
              forward_id: "fwd-rollback",
              host_id: "devbox-a",
              remote_port: 3000,
              local_port: 49202,
              local_url: "http://127.0.0.1:49202",
            },
          }),
        );
        return;
      }
      if (req.url === "/api/v1/remote_worktree/port_forward_stop") {
        stoppedIds.push(String(body.forward_id || ""));
        res.end(JSON.stringify({ status: "ok", result: { forward_id: body.forward_id, stopped: true } }));
      }
    });

    const handlers = new Map<string, (event: { sender: WebContents }, ...args: unknown[]) => unknown>();
    const fakeIpcMain: Pick<IpcMain, "handle"> = {
      handle: (channel, listener) => {
        handlers.set(channel, listener as (event: { sender: WebContents }, ...args: unknown[]) => unknown);
      },
    };
    const authorizedSender = { id: 1 } as WebContents;
    const manager = createFakeManager();

    registerEmbeddedBrowserIpc({
      ipcMain: fakeIpcMain,
      isAuthorizedWorkspaceSender: (s) => s === authorizedSender,
      isLocalServer: () => true,
      getManager: () => manager,
      ensureManager: () => manager,
      resolveRuntimeRoot: () => "/tmp",
      getActiveServerAuthParams: async () => ({ baseUrl: url }),
    });

    // Invalid profileId causes openTab to return { ok: false }, triggering immediate forward rollback.
    const res = (await handlers.get("looper-desktop:browser-open-remote-preview")!(
      { sender: authorizedSender },
      {
        worktreeKey: "wt-1",
        hostId: "devbox-a",
        remotePort: 3000,
        profileId: "INVALID PROFILE!!!",
      },
    )) as { ok: boolean; errorCode?: string };

    expect(res.ok).toBe(false);
    expect(res.errorCode).toBe("BROWSER_OPEN_FAILED");
    expect(stoppedIds).toEqual(["fwd-rollback"]);
  });

  it("fails closed when remote_execution.worktree_preview is disabled (403)", async () => {
    const { url } = await startMockServer((_req, res) => {
      res.writeHead(403, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          status: "error",
          error: { code: "FORBIDDEN", reason: "feature_disabled", message: "Disabled" },
        }),
      );
    });

    const handlers = new Map<string, (event: { sender: WebContents }, ...args: unknown[]) => unknown>();
    const fakeIpcMain: Pick<IpcMain, "handle"> = {
      handle: (channel, listener) => {
        handlers.set(channel, listener as (event: { sender: WebContents }, ...args: unknown[]) => unknown);
      },
    };
    const authorizedSender = { id: 1 } as WebContents;
    const manager = createFakeManager();

    registerEmbeddedBrowserIpc({
      ipcMain: fakeIpcMain,
      isAuthorizedWorkspaceSender: (s) => s === authorizedSender,
      isLocalServer: () => true,
      getManager: () => manager,
      ensureManager: () => manager,
      resolveRuntimeRoot: () => "/tmp",
      getActiveServerAuthParams: async () => ({ baseUrl: url }),
    });

    const res = (await handlers.get("looper-desktop:browser-open-remote-preview")!(
      { sender: authorizedSender },
      { worktreeKey: "wt-1", hostId: "devbox-a", remotePort: 5173 },
    )) as { ok: boolean; enabled: boolean; reason?: string };

    expect(res).toMatchObject({ ok: false, enabled: false, reason: "feature_disabled" });
    expect(manager.listTabs()).toHaveLength(0);
  });
});
