// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { DegradedBanner } from "@/components/degraded-banner";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let container: HTMLDivElement;
let root: Root;
let fetcher: ReturnType<typeof vi.fn>;

const degradedBody = {
  state: "degraded",
  reason: "database_unreachable",
  since: "2030-01-01T00:00:00+00:00",
  attempts: 4,
  last_error_class: "ConnectError",
};

beforeEach(() => {
  vi.useFakeTimers();
  fetcher = vi.fn(async () => Response.json(degradedBody));
  vi.stubGlobal("fetch", fetcher);
  container = document.createElement("div");
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("polls the liveness route and announces the degraded state", async () => {
  await act(async () => root.render(<DegradedBanner />));
  const banner = container.querySelector('[role="status"]');
  expect(banner?.textContent).toContain("the database is not reachable — is its container or server running?");
  expect(banner?.textContent).toContain("4 connection attempts");
  expect(fetcher).toHaveBeenCalledWith(
    "/api/v1/system/health",
    expect.objectContaining({ method: "POST", body: "{}" }),
  );
});

it("shows nothing on the healthy liveness projection and appears on a later poll", async () => {
  fetcher.mockImplementationOnce(async () =>
    Response.json({ status: "ok", result: { status: "ok", scheduler: { running: true } } }));
  await act(async () => root.render(<DegradedBanner />));
  expect(container.textContent).toBe("");
  await act(async () => vi.advanceTimersByTimeAsync(5000));
  expect(container.textContent).toContain("Looper is degraded");
});

it("tolerates a typed 503 and a connection failure without throwing", async () => {
  fetcher
    .mockImplementationOnce(async () =>
      new Response(JSON.stringify({ status: "error", error: { code: "unavailable" } }), { status: 503 }))
    .mockImplementationOnce(async () => {
      throw new TypeError("Connection unavailable");
    })
    .mockImplementationOnce(async () => Response.json(degradedBody));
  await act(async () => root.render(<DegradedBanner />));
  expect(container.textContent).toBe("");
  await act(async () => vi.advanceTimersByTimeAsync(5000));
  expect(container.textContent).toBe("");
  await act(async () => vi.advanceTimersByTimeAsync(5000));
  expect(container.textContent).toContain("Looper is degraded");
});

it("stops polling on unmount", async () => {
  await act(async () => root.render(<DegradedBanner />));
  act(() => root.unmount());
  expect((fetcher.mock.calls[0][1] as RequestInit).signal?.aborted).toBe(true);
  const calls = fetcher.mock.calls.length;
  await act(async () => vi.advanceTimersByTimeAsync(15000));
  expect(fetcher).toHaveBeenCalledTimes(calls);
  root = createRoot(container);
});
