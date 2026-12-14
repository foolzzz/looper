import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import {
  LOCAL_SERVER_ID,
  ServerStore,
  exchangePairingCode,
  parsePairingUri,
  selectReachableEndpoint,
} from "./server-store";

const tempDirs: string[] = [];
const servers: http.Server[] = [];

function makeTempFile(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "looper-desktop-store-"));
  tempDirs.push(dir);
  return path.join(dir, "servers.json");
}

async function startTestServer(handler: http.RequestListener): Promise<string> {
  const server = http.createServer(handler);
  servers.push(server);
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", () => resolve()));
  const addr = server.address();
  if (!addr || typeof addr === "string") throw new Error("Expected numeric port");
  return `http://127.0.0.1:${addr.port}`;
}

afterEach(async () => {
  while (servers.length > 0) {
    const srv = servers.pop()!;
    await new Promise<void>((resolve) => srv.close(() => resolve()));
  }
  while (tempDirs.length > 0) {
    fs.rmSync(tempDirs.pop()!, { recursive: true, force: true });
  }
});

describe("server-store & pairing", () => {
  it("parses looper://pair URIs with alt Relay URL and sha256 fingerprint", () => {
    const fpHex = crypto.createHash("sha256").update("cert").digest("hex");
    const parsed = parsePairingUri(
      `looper://pair?url=https%3A%2F%2F192.168.1.10%3A8443&code=pair-123&alt=https%3A%2F%2Frelay.example.test&fp=sha256%3A${fpHex}&name=Home%20Mac`,
    );
    expect(parsed).toEqual({
      url: "https://192.168.1.10:8443",
      code: "pair-123",
      altUrl: "https://relay.example.test",
      certSha256: fpHex,
      name: "Home Mac",
    });

    expect(() => parsePairingUri("javascript:alert(1)")).toThrow();
    expect(() => parsePairingUri("looper://pair?url=https://a.test")).toThrow();
  });

  it("probes Direct endpoint first and falls back to Relay when primary is unreachable", async () => {
    const relayUrl = await startTestServer((_req, res) => {
      res.writeHead(200);
      res.end("ok");
    });

    const chosen = await selectReachableEndpoint({
      primaryUrl: "http://127.0.0.1:1",
      altUrl: relayUrl,
      timeoutMs: 300,
    });
    expect(chosen).toEqual({ url: relayUrl, via: "relay" });

    const directUrl = await startTestServer((_req, res) => {
      res.writeHead(200);
      res.end("direct");
    });
    const chosenDirect = await selectReachableEndpoint({
      primaryUrl: directUrl,
      altUrl: relayUrl,
      timeoutMs: 500,
    });
    expect(chosenDirect).toEqual({ url: directUrl, via: "direct" });
  });

  it("exchanges pairing code with macos platform and falls back to ios on legacy 400", async () => {
    const seenPlatforms: string[] = [];
    const legacyUrl = await startTestServer((req, res) => {
      let body = "";
      req.on("data", (c) => (body += c));
      req.on("end", () => {
        const parsed = JSON.parse(body) as { platform: string; code: string };
        seenPlatforms.push(parsed.platform);
        if (parsed.platform !== "ios") {
          res.writeHead(400, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ error: "invalid_request" }));
          return;
        }
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(
          JSON.stringify({
            device_id: "dev-1",
            device_token: "looper_dev_abc",
            scope: "full",
            server_name: "Legacy Box",
            server_version: "2.15.81",
          }),
        );
      });
    });

    const result = await exchangePairingCode({
      endpointUrl: legacyUrl,
      code: "code-1",
      deviceName: "MacBook Pro",
      appVersion: "0.1.0",
      platform: "macos",
    });
    expect(seenPlatforms).toEqual(["macos", "ios"]);
    expect(result.deviceId).toBe("dev-1");
    expect(result.deviceToken).toBe("looper_dev_abc");
  });

  it("persists remote servers, protects local server, and switches active selection", () => {
    const file = makeTempFile();
    const store = new ServerStore(file, "http://127.0.0.1:8767");
    expect(store.getActive().id).toBe(LOCAL_SERVER_ID);

    const added = store.addRemoteServer({
      name: "Cloud Looper",
      url: "https://looper.example.test/dashboard",
      authMode: "device_token",
      deviceId: "dev-9",
      encryptedTokenB64: "ZW5j",
    });
    expect(added.url).toBe("https://looper.example.test");
    expect(store.getActive().id).toBe(added.id);

    // Reload from disk and verify 0600 permissions + state restoration.
    const stat = fs.statSync(file);
    expect(stat.mode & 0o077).toBe(0);
    const reloaded = new ServerStore(file, "http://127.0.0.1:8767");
    expect(reloaded.list().length).toBe(2);
    expect(reloaded.getActive().id).toBe(added.id);

    expect(() => reloaded.removeRemoteServer(LOCAL_SERVER_ID)).toThrow();
    expect(reloaded.removeRemoteServer(added.id)).toBe(true);
    expect(reloaded.getActive().id).toBe(LOCAL_SERVER_ID);
  });
});
