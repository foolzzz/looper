import { describe, expect, it } from "vitest";
import {
  type TrayRunningTaskItem,
  type TrayServerOption,
  buildTrayPresentation,
  computeNeedsYouCount,
  extractTrayGateItem,
  findSimpleApproveOption,
  findSimpleRejectOption,
} from "./tray-controller";

const localServer: TrayServerOption = {
  id: "local",
  kind: "local",
  name: "Local Looper",
  url: "http://127.0.0.1:8767",
};

const remoteServer: TrayServerOption = {
  id: "srv-1",
  kind: "remote",
  name: "Studio Mac",
  url: "https://studio.example.test",
};

describe("tray-controller", () => {
  it("extracts gate items and determines safe quick-approve options", () => {
    const simpleGate = extractTrayGateItem({
      task: { task_id: "t-1", name: "Deploy v2" },
      gate: {
        step: "confirm-deploy",
        topic: "Approve staging deployment",
        opened_at: "2026-12-01T10:00:00Z",
        agenda: [
          {
            id: "q1",
            question: "Proceed with staging rollout?",
            options: ["Approve and deploy", "Hold"],
            status: "open",
          },
        ],
      },
    });
    expect(simpleGate).toMatchObject({
      taskId: "t-1",
      taskName: "Deploy v2",
      step: "confirm-deploy",
      topic: "Approve staging deployment",
      agendaItemId: "q1",
      quickApproveOption: "Approve and deploy",
    });

    // Multi-question gate should NOT expose blind quick-approve
    expect(
      findSimpleApproveOption([
        { id: "q1", options: ["Yes", "No"], status: "open" },
        { id: "q2", options: ["A", "B"], status: "open" },
      ]),
    ).toEqual({ agendaItemId: "q1", option: null });

    // Free-form single question should NOT expose blind quick-approve
    expect(
      findSimpleApproveOption([{ id: "q1", options: [], status: "open" }]),
    ).toEqual({ agendaItemId: "q1", option: null });

    // Gate with no open agenda items allows simple confirm
    expect(findSimpleApproveOption([])).toEqual({ agendaItemId: null, option: "Approved" });

    // Reject option detection
    expect(
      findSimpleRejectOption([
        { id: "q1", options: ["Approve", "Reject and revise"], status: "open" },
      ]),
    ).toEqual({ agendaItemId: "q1", option: "Reject and revise" });
    expect(
      findSimpleRejectOption([{ id: "q1", options: ["Warm", "Cool"], status: "open" }]),
    ).toEqual({ agendaItemId: "q1", option: null });
  });

  it("shows amber attention badge and actionable gate items when needsYou > 0", () => {
    const gateA = extractTrayGateItem({
      task: { task_id: "task/a", name: "API Migration" },
      gate: {
        step: "gate-1",
        topic: "Schema review",
        agenda: [{ id: "q1", question: "Ready to migrate?", options: ["Approve", "Reject"], status: "open" }],
      },
    })!;
    const gateB = extractTrayGateItem({
      task: { task_id: "task-b", name: "UI Polish" },
      gate: {
        step: "gate-2",
        topic: "Pick color palette",
        agenda: [{ id: "q1", question: "Which theme?", options: ["Warm", "Cool"], status: "open" }],
      },
    })!;

    const presentation = buildTrayPresentation({
      activeServer: localServer,
      servers: [localServer, remoteServer],
      reachable: true,
      version: "2.16.0",
      runningTasksCount: 3,
      readyTasksCount: 1,
      attentionTasksCount: 1,
      attentionTotal: 4,
      waitingUserGates: [gateA, gateB],
      waitingUserGatesTotal: 2,
      desktopServiceRunning: true,
    });

    expect(presentation.needsYouCount).toBe(4);
    expect(presentation.hasAttention).toBe(true);
    expect(presentation.iconVariant).toBe("attention");
    expect(presentation.title).toBe(" 4");

    const gateAMenu = presentation.items.find((item) => item.label?.includes("API Migration"));
    expect(gateAMenu?.submenu).toBeDefined();
    expect(gateAMenu!.submenu!.some((sub) => sub.action?.type === "approve-gate")).toBe(true);
    expect(
      gateAMenu!.submenu!.some(
        (sub) =>
          sub.action?.type === "reject-gate" &&
          sub.action.text === "Reject" &&
          sub.action.agendaItemId === "q1" &&
          sub.action.option === "Reject",
      ),
    ).toBe(true);
    expect(
      gateAMenu!.submenu!.some(
        (sub) => sub.action?.type === "open-gate" && sub.action.hash === "#tasks/task%2Fa",
      ),
    ).toBe(true);

    // Gate B has ambiguous choices (Warm/Cool), so no direct approve-gate action,
    // but still provides a fallback Reject action and Open Gate.
    const gateBMenu = presentation.items.find((item) => item.label?.includes("UI Polish"));
    expect(gateBMenu?.submenu?.some((sub) => sub.action?.type === "approve-gate")).toBe(false);
    expect(
      gateBMenu?.submenu?.some(
        (sub) =>
          sub.action?.type === "reject-gate" &&
          sub.action.text === "Rejected from Desktop Tray" &&
          sub.action.agendaItemId === null &&
          sub.action.option === null,
      ),
    ).toBe(true);
    expect(gateBMenu?.submenu?.some((sub) => sub.action?.type === "open-gate")).toBe(true);

    // Contains Quick Ask, Running Tasks, Switch Server, and Quit
    expect(presentation.items.some((item) => item.action?.type === "open-quick-ask")).toBe(true);
    expect(presentation.items.some((item) => item.label === "Running Tasks: 3")).toBe(true);
    const switcher = presentation.items.find((item) => item.label === "Switch Server");
    expect(switcher?.submenu?.filter((s) => s.type === "radio").length).toBe(2);
    expect(presentation.items.some((item) => item.action?.type === "quit")).toBe(true);
  });

  it("stays quiet when attention is 0 or server is offline", () => {
    const quiet = buildTrayPresentation({
      activeServer: localServer,
      servers: [localServer],
      reachable: true,
      version: "2.16.0",
      runningTasksCount: 0,
      readyTasksCount: 0,
      attentionTasksCount: 0,
      attentionTotal: null,
      waitingUserGates: [],
      waitingUserGatesTotal: 0,
    });
    expect(quiet.hasAttention).toBe(false);
    expect(quiet.iconVariant).toBe("normal");
    expect(quiet.title).toBe("");

    expect(
      computeNeedsYouCount({
        reachable: false,
        attentionTotal: 5,
        waitingUserGatesTotal: 3,
        attentionTasksCount: 2,
      }),
    ).toBe(0);
  });

  it("localizes tray menu labels and default server name in zh while keeping custom server names", () => {
    const zh = buildTrayPresentation({
      activeServer: localServer,
      servers: [localServer, remoteServer],
      reachable: true,
      version: "2.16.0",
      runningTasksCount: 2,
      readyTasksCount: 1,
      attentionTasksCount: 0,
      attentionTotal: 0,
      waitingUserGates: [],
      waitingUserGatesTotal: 0,
      desktopServiceRunning: false,
      locale: "zh",
    });

    expect(zh.items[0].label).toBe("本地服务 (v2.16.0)");
    expect(zh.tooltip).toContain("Looper (本地服务)");
    expect(zh.items.some((item) => item.label === "快速提问…")).toBe(true);
    expect(zh.items.some((item) => item.label === "运行中任务: 2")).toBe(true);
    expect(zh.items.some((item) => item.label === "退出 Looper")).toBe(true);

    const switcher = zh.items.find((item) => item.label === "切换服务器");
    expect(switcher?.submenu?.[0].label).toBe("本地服务 (http://127.0.0.1:8767)");
    expect(switcher?.submenu?.[1].label).toBe("Studio Mac (https://studio.example.test)");

    const langMenu = zh.items.find((item) => item.label === "语言 / Language");
    expect(langMenu?.submenu).toEqual([
      {
        label: "中文 (简体)",
        type: "radio",
        checked: true,
        action: { type: "set-locale", locale: "zh" },
      },
      {
        label: "English",
        type: "radio",
        checked: false,
        action: { type: "set-locale", locale: "en" },
      },
    ]);
  });

  it("renders Running Tasks submenu (capped at 8) with open-workbench and stop-task actions plus zh gate rejection", () => {
    const runningTasks: TrayRunningTaskItem[] = Array.from({ length: 10 }, (_, idx) => ({
      taskId: `task/${idx + 1}`,
      name: `Worker Job ${idx + 1}`,
      projectName: idx === 0 ? "Core" : null,
      status: "executing",
    }));
    const gateZh = extractTrayGateItem({
      task: { task_id: "t-zh", name: "发布评审" },
      gate: {
        step: "s1",
        topic: "确认发布",
        agenda: [{ id: "a1", question: "是否发布？", options: [], status: "open" }],
      },
    })!;

    const en = buildTrayPresentation({
      activeServer: localServer,
      servers: [localServer],
      reachable: true,
      version: "2.16.0",
      runningTasksCount: 10,
      readyTasksCount: 0,
      attentionTasksCount: 0,
      attentionTotal: 0,
      waitingUserGates: [],
      waitingUserGatesTotal: 0,
      runningTasks,
      locale: "en",
    });

    const runningMenu = en.items.find((item) => item.label === "Running Tasks (10)");
    expect(runningMenu?.submenu).toBeDefined();
    // 8 tasks + separator + "View All Running Tasks…" = 10 entries
    expect(runningMenu!.submenu!.length).toBe(10);
    const firstTaskNode = runningMenu!.submenu![0];
    expect(firstTaskNode.label).toContain("[Core] Worker Job 1");
    expect(firstTaskNode.submenu).toEqual([
      {
        label: "Open in Workbench",
        action: { type: "open-workbench", hash: "#work/task/task%2F1" },
      },
      {
        label: "Stop Task",
        action: { type: "stop-task", taskId: "task/1" },
      },
    ]);

    const zh = buildTrayPresentation({
      activeServer: localServer,
      servers: [localServer],
      reachable: true,
      version: "2.16.0",
      runningTasksCount: 1,
      readyTasksCount: 0,
      attentionTasksCount: 1,
      attentionTotal: 1,
      waitingUserGates: [gateZh],
      waitingUserGatesTotal: 1,
      runningTasks: [runningTasks[0]],
      locale: "zh",
    });

    const zhRunningMenu = zh.items.find((item) => item.label === "运行中任务 (1)");
    expect(zhRunningMenu?.submenu?.[0].submenu).toEqual([
      {
        label: "在工作台打开",
        action: { type: "open-workbench", hash: "#work/task/task%2F1" },
      },
      {
        label: "停止任务",
        action: { type: "stop-task", taskId: "task/1" },
      },
    ]);
    const zhGateMenu = zh.items.find((item) => item.label?.includes("发布评审"));
    expect(
      zhGateMenu?.submenu?.some(
        (sub) => sub.action?.type === "reject-gate" && sub.action.text === "已从桌面菜单栏驳回",
      ),
    ).toBe(true);
  });

  it("reflects custom, disabled, and shared Quick Ask shortcuts in tray menu items", () => {
    const base = {
      activeServer: localServer,
      servers: [localServer],
      reachable: true,
      version: "2.16.0",
      runningTasksCount: 0,
      readyTasksCount: 0,
      attentionTasksCount: 0,
      attentionTotal: 0,
      waitingUserGates: [],
      waitingUserGatesTotal: 0,
    };

    const custom = buildTrayPresentation({
      ...base,
      quickAskAccelerator: "CommandOrControl+Shift+Space",
    });
    expect(custom.items.find((i) => i.action?.type === "open-quick-ask")?.accelerator).toBe(
      "CommandOrControl+Shift+Space",
    );
    expect(custom.items.find((i) => i.action?.type === "open-workbench")?.accelerator).toBe(
      "CommandOrControl+Shift+L",
    );

    const disabled = buildTrayPresentation({
      ...base,
      quickAskAccelerator: null,
    });
    expect(disabled.items.find((i) => i.action?.type === "open-quick-ask")?.accelerator).toBeUndefined();
    expect(disabled.items.find((i) => i.action?.type === "open-workbench")?.accelerator).toBe(
      "CommandOrControl+Shift+L",
    );

    const claimedWorkbench = buildTrayPresentation({
      ...base,
      quickAskAccelerator: "CommandOrControl+Shift+L",
    });
    expect(claimedWorkbench.items.find((i) => i.action?.type === "open-quick-ask")?.accelerator).toBe(
      "CommandOrControl+Shift+L",
    );
    expect(
      claimedWorkbench.items.find((i) => i.action?.type === "open-workbench")?.accelerator,
    ).toBeUndefined();
  });

  it("surfaces open peer-critic consensus concerns and collaboration alerts in tray menu in zh and en", () => {
    const runningTasks: TrayRunningTaskItem[] = [
      {
        taskId: "t-cons-1",
        name: "Autonomous Room",
        projectName: "Core",
        status: "running",
        openConcernsCount: 2,
      },
      {
        taskId: "t-alert-2",
        name: "Refactor API",
        status: "running",
        hasCollaborationAlert: true,
      },
    ];

    const en = buildTrayPresentation({
      activeServer: localServer,
      servers: [localServer],
      reachable: true,
      version: "2.16.0",
      runningTasksCount: 2,
      readyTasksCount: 0,
      attentionTasksCount: 0,
      attentionTotal: 0,
      waitingUserGates: [],
      waitingUserGatesTotal: 0,
      runningTasks,
      openConsensusConcernsCount: 2,
      locale: "en",
    });

    expect(en.items.some((i) => i.label === "⚠ Open Peer Concerns: 2")).toBe(true);
    const enRunning = en.items.find((i) => i.label === "Running Tasks (2)");
    expect(enRunning?.submenu?.[0].label).toContain("⚠ 2 concerns");
    expect(enRunning?.submenu?.[1].label).toContain("⚠ Alert");

    const zh = buildTrayPresentation({
      activeServer: localServer,
      servers: [localServer],
      reachable: true,
      version: "2.16.0",
      runningTasksCount: 2,
      readyTasksCount: 0,
      attentionTasksCount: 0,
      attentionTotal: 0,
      waitingUserGates: [],
      waitingUserGatesTotal: 0,
      runningTasks,
      openConsensusConcernsCount: 2,
      locale: "zh",
    });

    expect(zh.items.some((i) => i.label === "⚠ 同行质询待收敛: 2")).toBe(true);
    const zhRunning = zh.items.find((i) => i.label === "运行中任务 (2)");
    expect(zhRunning?.submenu?.[0].label).toContain("⚠ 2 质询");
    expect(zhRunning?.submenu?.[1].label).toContain("⚠ 协作告警");
  });

  it("renders live worker micro-status lines with @seat_key, Open Worker, Popout, and IDE/Terminal actions", () => {
    const activeWorkers = [
      {
        dispatchId: "lw-10",
        taskId: "task-9",
        managerId: "devbot",
        botName: "DevBot",
        seatKey: "backend",
        state: "working",
        workDir: "/tmp/wt-backend",
        currentActivity: "pytest tests/test_fleet.py",
        currentActivityKind: "tool",
        currentActivityStartedAt: "2026-12-22T00:00:00Z",
      },
    ];
    const nowMs = Date.parse("2026-12-22T00:00:14Z");

    const zh = buildTrayPresentation({
      activeServer: localServer,
      servers: [localServer],
      reachable: true,
      version: "2.16.0",
      runningTasksCount: 1,
      readyTasksCount: 0,
      attentionTasksCount: 0,
      attentionTotal: 0,
      waitingUserGates: [],
      waitingUserGatesTotal: 0,
      activeWorkers,
      isLocalServer: true,
      preferredIdeApp: { id: "cursor", label: "Cursor" },
      preferredTerminalApp: { id: "ghostty", label: "Ghostty" },
      nowMs,
      locale: "zh",
    });

    const zhWorker = zh.items.find((i) => i.label?.startsWith("⚡ DevBot › @backend:"));
    expect(zhWorker?.label).toBe("⚡ DevBot › @backend: ⚙ pytest tests/test_fleet.py (14s)");
    expect(zhWorker?.submenu).toEqual([
      {
        label: "打开 Worker 对话",
        action: { type: "open-workbench", hash: "#work/task/task-9/agent/live-lw-10" },
      },
      {
        label: "独立窗口",
        action: {
          type: "open-popout",
          hash: "#work/task/task-9/agent/live-lw-10",
          title: "DevBot › @backend",
        },
      },
      { type: "separator" },
      {
        label: "在 Cursor 中打开",
        action: { type: "open-worktree-ide", dirPath: "/tmp/wt-backend", appId: "cursor" },
      },
      {
        label: "在 Ghostty 中打开终端",
        action: {
          type: "open-worktree-terminal",
          dirPath: "/tmp/wt-backend",
          appId: "ghostty",
          key: "worker:lw-10",
          routeHash: "#work/task/task-9/agent/live-lw-10",
        },
      },
    ]);

    // Remote server hides local IDE & terminal actions
    const enRemote = buildTrayPresentation({
      activeServer: remoteServer,
      servers: [localServer, remoteServer],
      reachable: true,
      version: "2.16.0",
      runningTasksCount: 1,
      readyTasksCount: 0,
      attentionTasksCount: 0,
      attentionTotal: 0,
      waitingUserGates: [],
      waitingUserGatesTotal: 0,
      activeWorkers,
      isLocalServer: false,
      preferredIdeApp: { id: "cursor", label: "Cursor" },
      preferredTerminalApp: { id: "terminal", label: "Terminal" },
      nowMs,
      locale: "en",
    });

    const enWorker = enRemote.items.find((i) => i.label?.startsWith("⚡ DevBot › @backend:"));
    expect(enWorker?.submenu).toEqual([
      {
        label: "Open Worker",
        action: { type: "open-workbench", hash: "#work/task/task-9/agent/live-lw-10" },
      },
      {
        label: "Open Popout Window",
        action: {
          type: "open-popout",
          hash: "#work/task/task-9/agent/live-lw-10",
          title: "DevBot › @backend",
        },
      },
    ]);
  });

  it("groups Bot Sessions with recursive child Workers and 1-click IDE/Terminal actions", () => {
    const nowMs = Date.parse("2026-12-22T00:01:00Z");
    const activeSessions = [
      {
        botId: "manager",
        botName: "Manager",
        sessionKey: "workspace:web:ws-1",
        chatSessionId: "ws-1",
        kind: "workspace",
        title: "Desktop IDE Refactor",
        projectId: "proj-1",
        projectName: "Looper",
        runtimeState: "working" as const,
        status: "working" as const,
        legacyTaskId: null,
        taskStatus: null,
        primaryWorkDir: "/tmp/looper",
        worktreePath: "/tmp/looper-wt",
        waitingGates: 0,
        activeWorkerCount: 2,
        totalWorkerCount: 2,
        lastActiveAt: "2026-12-22T00:00:55Z",
      },
    ];
    const activeWorkers = [
      {
        dispatchId: "lw-parent",
        taskId: null,
        managerId: "manager",
        botName: "Manager",
        coordinatorSessionKey: "workspace:web:ws-1",
        chatSessionId: "ws-1",
        seatKey: "desktop",
        state: "working",
        workDir: "/tmp/looper-wt",
        parentDispatchId: null,
        treeDepth: 1,
        currentActivity: "Running vitest",
        currentActivityKind: "tool",
        currentActivityStartedAt: "2026-12-22T00:00:40Z",
      },
      {
        dispatchId: "lw-sub",
        taskId: null,
        managerId: "manager",
        botName: "Manager",
        coordinatorSessionKey: "workspace:web:ws-1",
        chatSessionId: "ws-1",
        seatKey: "packager",
        state: "working",
        workDir: "/tmp/looper-wt-sub",
        parentDispatchId: "lw-parent",
        treeDepth: 2,
        currentActivity: "Inspecting bundle",
        currentActivityKind: "thinking",
        currentActivityStartedAt: "2026-12-22T00:00:50Z",
      },
    ];

    const zh = buildTrayPresentation({
      activeServer: localServer,
      servers: [localServer],
      reachable: true,
      version: "2.16.0",
      runningTasksCount: 1,
      readyTasksCount: 0,
      attentionTasksCount: 0,
      attentionTotal: 0,
      waitingUserGates: [],
      waitingUserGatesTotal: 0,
      activeSessions,
      activeWorkers,
      isLocalServer: true,
      preferredIdeApp: { id: "vscode", label: "VS Code" },
      preferredTerminalApp: { id: "iterm", label: "iTerm" },
      nowMs,
      locale: "zh",
    });

    expect(zh.items.some((i) => i.label === "Bot 会话与 Worker (1 会话 · 2/2 活跃)")).toBe(true);
    const sessNode = zh.items.find((i) => i.label?.includes("秘书 · Desktop IDE Refactor [Looper]"));
    expect(sessNode).toBeDefined();
    expect(sessNode?.submenu?.some((s) => s.action?.type === "open-worktree-ide" && s.action.dirPath === "/tmp/looper-wt")).toBe(true);
    expect(sessNode?.submenu?.some((s) => s.action?.type === "open-worktree-terminal" && s.action.appId === "iterm")).toBe(true);
    // Recursive child worker rows inside session submenu
    expect(sessNode?.submenu?.some((s) => s.label?.includes("↳ @desktop: ⚙ Running vitest (20s)"))).toBe(true);
    expect(sessNode?.submenu?.some((s) => s.label?.includes("└─ @packager: ◌ Inspecting bundle (10s)"))).toBe(true);
  });

  it("surfaces Needs You Work Items with 1-click answer actions and Blocked Contract Gates in zh and en", () => {
    const sampleWorkItem = {
      itemId: "wi_a1b2c3d4e5f6",
      title: "Approve canary rollout",
      summary: "",
      status: "needs_you" as const,
      priority: "high" as const,
      managerId: "manager",
      projectId: null,
      sessionKey: null,
      workerDispatchId: null,
      sourceKind: "watch_pr",
      sourceRef: "w_1",
      asks: [
        {
          id: "q1",
          question: "Ship canary to 10% traffic?",
          options: [
            { key: "ship", label: "Ship now", description: null },
            { key: "hold", label: "Hold", description: null },
          ],
          recommendedIndex: 0,
          multiSelect: false,
          allowFreeText: true,
        },
      ],
      answers: [],
      needsYouSince: "2026-12-27T01:00:00Z",
      wakeSourceKind: null,
      wakeSourceId: null,
      wakeAt: null,
      wakeReason: "",
      wakeFiredAt: null,
      version: 3,
      createdBy: "system",
      createdAt: "2026-12-27T00:00:00Z",
      updatedAt: "2026-12-27T01:00:00Z",
      closedAt: null,
    };

    const en = buildTrayPresentation({
      activeServer: localServer,
      servers: [localServer],
      reachable: true,
      version: "2.16.0",
      runningTasksCount: 1,
      readyTasksCount: 0,
      attentionTasksCount: 0,
      attentionTotal: 0,
      waitingUserGates: [],
      waitingUserGatesTotal: 0,
      needsYouWorkItems: [sampleWorkItem],
      needsYouWorkItemsTotal: 1,
      blockedContractGatesCount: 2,
      locale: "en",
    });

    expect(en.needsYouCount).toBe(3);
    expect(en.hasAttention).toBe(true);
    expect(en.iconVariant).toBe("attention");
    expect(en.title).toBe(" 3");
    expect(en.items.some((i) => i.label === "Needs You (1)")).toBe(true);
    expect(en.items.some((i) => i.label === "⛔ Blocked Contract Gates: 2")).toBe(true);
    const wiNode = en.items.find((i) => i.label === "▲ Approve canary rollout");
    expect(wiNode?.submenu?.some((s) => s.label === "★ Ship now" && s.action?.type === "answer-work-item")).toBe(
      true,
    );

    const zh = buildTrayPresentation({
      activeServer: localServer,
      servers: [localServer],
      reachable: true,
      version: "2.16.0",
      runningTasksCount: 1,
      readyTasksCount: 0,
      attentionTasksCount: 0,
      attentionTotal: 0,
      waitingUserGates: [],
      waitingUserGatesTotal: 0,
      needsYouWorkItems: [sampleWorkItem],
      needsYouWorkItemsTotal: 1,
      blockedContractGatesCount: 1,
      locale: "zh",
    });

    expect(zh.needsYouCount).toBe(2);
    expect(zh.items.some((i) => i.label === "待你拍板 (1)")).toBe(true);
    expect(zh.items.some((i) => i.label === "⛔ 契约门禁拦截: 1")).toBe(true);
  });
});
