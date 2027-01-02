// @vitest-environment happy-dom
import { act } from "react";
import { type Root, createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkRouteCapsules } from "@/components/work-route-capsule";
import type { ParsedRouteProposalBlock } from "@/lib/api-session-routing";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function makeProposal(overrides: Partial<ParsedRouteProposalBlock> = {}): ParsedRouteProposalBlock {
  return {
    kind: "proposal",
    event_id: "sre-ui-1",
    state: "proposed",
    needs_you: false,
    reason: "low_confidence",
    from_bot_id: "manager",
    from_bot_name: "Secretary",
    subject: "Investigate billing sync",
    confidence: 0.55,
    hop_depth: 1,
    candidates: [
      {
        to_bot_id: "bot-b",
        to_bot_name: "Billing Bot",
        target_session_key: "workspace:web:ws-b",
        label: "Billing Bot · ws-b",
      },
    ],
    raw: "[ROUTE_PROPOSAL #sre-ui-1]{}",
    ...overrides,
  };
}

describe("WorkRouteCapsules proposal confirmation resilience", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  const settle = async () => {
    for (let i = 0; i < 6; i++) {
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
    }
  };

  it("reconciles and renders confirmed capsule when confirm_proposal fails after server commit", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/session_routing/confirm_proposal") {
        return new Response(
          JSON.stringify({
            status: "error",
            error: { code: "conflict", message: "route event already routed" },
          }),
          { status: 409, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url === "/api/v1/session_routing/events_list") {
        return new Response(
          JSON.stringify({
            status: "ok",
            result: {
              events: [
                {
                  id: "sre-ui-1",
                  source_bot_id: "manager",
                  source_session_key: "main",
                  source_message_id: null,
                  from_bot_id: "manager",
                  to_bot_id: "bot-b",
                  target_session_key: "workspace:web:ws-b",
                  target_mode: "existing_session",
                  route_kind: "auto_route",
                  confidence: 1,
                  hop_depth: 0,
                  visited_sessions: ["manager:main", "bot-b:workspace:web:ws-b"],
                  project_id: null,
                  subject: "Investigate billing sync",
                  brief: "Check billing",
                  handoff_summary: null,
                  candidates: [],
                  state: "routed",
                  rerouted_to_event_id: null,
                  correlation_id: "route-sre-ui-1",
                  created_at: "2026-10-17T08:00:00Z",
                  updated_at: "2026-10-17T08:01:00Z",
                },
              ],
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ status: "ok", result: {} }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });
    vi.stubGlobal("fetch", fetchMock);

    await act(async () => {
      root.render(<WorkRouteCapsules blocks={[makeProposal()]} />);
    });
    await settle();

    const pill = container.querySelector<HTMLButtonElement>('[data-route-proposal-pill="bot-b"]');
    expect(pill).toBeTruthy();

    await act(async () => {
      pill!.click();
    });
    await settle();

    expect(container.querySelector('[data-work-route-capsule="capsule"]')).toBeTruthy();
    expect(container.querySelector('[data-work-route-capsule="proposal"]')).toBeNull();
  });

  it("shares busy lock between candidate pills and Other target button while submitting", async () => {
    let resolveConfirm!: (value: Response) => void;
    const confirmPromise = new Promise<Response>((resolve) => {
      resolveConfirm = resolve;
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        if (String(input) === "/api/v1/session_routing/confirm_proposal") {
          return confirmPromise;
        }
        return new Response(JSON.stringify({ status: "ok", result: { events: [] } }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );

    await act(async () => {
      root.render(<WorkRouteCapsules blocks={[makeProposal()]} />);
    });
    await settle();

    const pill = container.querySelector<HTMLButtonElement>('[data-route-proposal-pill="bot-b"]')!;
    const otherBtn = container.querySelector<HTMLButtonElement>('[data-route-proposal-other="sre-ui-1"]')!;
    expect(otherBtn.disabled).toBe(false);

    await act(async () => {
      pill.click();
    });
    expect(pill.disabled).toBe(true);
    expect(otherBtn.disabled).toBe(true);

    resolveConfirm(
      new Response(
        JSON.stringify({
          status: "ok",
          result: {
            event: {
              id: "sre-ui-1",
              source_bot_id: "manager",
              source_session_key: "main",
              source_message_id: null,
              from_bot_id: "manager",
              to_bot_id: "bot-b",
              target_session_key: "workspace:web:ws-b",
              target_mode: "existing_session",
              route_kind: "auto_route",
              confidence: 1,
              hop_depth: 0,
              visited_sessions: [],
              project_id: null,
              subject: "Investigate billing sync",
              brief: "Check billing",
              handoff_summary: null,
              candidates: [],
              state: "routed",
              rerouted_to_event_id: null,
              correlation_id: "route-sre-ui-1",
              created_at: "2026-10-17T08:00:00Z",
              updated_at: "2026-10-17T08:01:00Z",
            },
            target_session: {
              bot_id: "bot-b",
              bot_name: "Billing Bot",
              session_key: "workspace:web:ws-b",
              chat_session_id: "ws-b",
              legacy_task_id: null,
            },
            correlation_id: "route-sre-ui-1",
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );
    await settle();
    expect(container.querySelector('[data-work-route-capsule="capsule"]')).toBeTruthy();
  });
});
