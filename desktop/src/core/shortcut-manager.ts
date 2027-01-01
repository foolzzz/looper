import {
  DEFAULT_QUICK_ASK_ACCELERATOR,
  DEFAULT_WORKBENCH_ACCELERATOR,
  SHORTCUT_PRESETS,
  type ShortcutConfig,
  type ShortcutStore,
  formatAcceleratorForDisplay,
  formatAcceleratorReadable,
  validateAccelerator,
} from "./shortcut-store";

export type WorkbenchPaneId = "chat" | "diff" | "terminal" | "browser";

export const WORKBENCH_PANE_IDS: readonly WorkbenchPaneId[] = [
  "chat",
  "diff",
  "terminal",
  "browser",
] as const;

export type WorkbenchMenuShortcutId =
  | "command_palette"
  | "toggle_task_board"
  | "pane_chat"
  | "pane_diff"
  | "pane_terminal"
  | "pane_browser"
  | "toggle_diff";

export interface WorkbenchMenuShortcutDefinition {
  id: WorkbenchMenuShortcutId;
  accelerator: string;
  labelZh: string;
  labelEn: string;
  pane?: WorkbenchPaneId;
  toggle?: boolean;
}

export interface WorkbenchMenuShortcutView extends WorkbenchMenuShortcutDefinition {
  displayLabel: string;
  readableLabel: string;
}

export const WORKBENCH_MENU_SHORTCUTS: readonly WorkbenchMenuShortcutDefinition[] = [
  {
    id: "command_palette",
    accelerator: "CommandOrControl+K",
    labelZh: "命令面板…",
    labelEn: "Command Palette…",
  },
  {
    id: "toggle_task_board",
    accelerator: "CommandOrControl+Shift+B",
    labelZh: "任务进度看板",
    labelEn: "Task Progress Board",
  },
  {
    id: "pane_chat",
    accelerator: "CommandOrControl+1",
    labelZh: "切换到对话面板",
    labelEn: "Focus Chat Pane",
    pane: "chat",
  },
  {
    id: "pane_diff",
    accelerator: "CommandOrControl+2",
    labelZh: "切换到实时 Diff 面板",
    labelEn: "Focus Live Diff Pane",
    pane: "diff",
  },
  {
    id: "pane_terminal",
    accelerator: "CommandOrControl+3",
    labelZh: "切换到终端面板",
    labelEn: "Focus Terminal Pane",
    pane: "terminal",
  },
  {
    id: "pane_browser",
    accelerator: "CommandOrControl+4",
    labelZh: "切换到内置浏览器面板",
    labelEn: "Focus Embedded Browser Pane",
    pane: "browser",
  },
  {
    id: "toggle_diff",
    accelerator: "CommandOrControl+Shift+D",
    labelZh: "切换实时 Diff",
    labelEn: "Toggle Live Diff",
    pane: "diff",
    toggle: true,
  },
] as const;

export function getWorkbenchMenuShortcuts(
  platform: NodeJS.Platform = process.platform,
): WorkbenchMenuShortcutView[] {
  return WORKBENCH_MENU_SHORTCUTS.map((item) => ({
    ...item,
    displayLabel: formatAcceleratorForDisplay(item.accelerator, platform),
    readableLabel: formatAcceleratorReadable(item.accelerator, platform),
  }));
}

export interface GlobalShortcutAdapter {
  register(accelerator: string, callback: () => void): boolean;
  unregister(accelerator: string): void;
  isRegistered?(accelerator: string): boolean;
}

export interface ShortcutPresetView {
  id: string;
  accelerator: string;
  labelZh: string;
  labelEn: string;
  displayLabel: string;
  readableLabel: string;
}

export interface ShortcutStateSnapshot {
  quickAskAccelerator: string | null;
  enabled: boolean;
  registeredAccelerator: string | null;
  registered: boolean;
  startupConflict: boolean;
  displayLabel: string;
  readableLabel: string;
  defaultDisplayLabel: string;
  workbenchAccelerator: string | null;
  presets: ShortcutPresetView[];
  platform: NodeJS.Platform;
}

export interface ShortcutSetInput {
  accelerator?: string | null;
  enabled?: boolean;
}

export interface ShortcutUpdateResult {
  ok: boolean;
  conflict?: boolean;
  invalid?: boolean;
  rolledBack?: boolean;
  error?: string;
  errorZh?: string;
  errorEn?: string;
  state: ShortcutStateSnapshot;
}

export interface GlobalShortcutManagerOptions {
  store: ShortcutStore;
  adapter: GlobalShortcutAdapter;
  onQuickAsk: () => void;
  onToggleWorkbench?: () => void;
  workbenchAccelerator?: string | null;
  platform?: NodeJS.Platform;
  skipOsRegistration?: boolean;
  onChange?: (state: ShortcutStateSnapshot) => void;
}

export class GlobalShortcutManager {
  private readonly store: ShortcutStore;
  private readonly adapter: GlobalShortcutAdapter;
  private readonly onQuickAsk: () => void;
  private readonly onToggleWorkbench?: () => void;
  private readonly workbenchAccelerator: string | null;
  private readonly platform: NodeJS.Platform;
  private readonly skipOsRegistration: boolean;
  private readonly onChange?: (state: ShortcutStateSnapshot) => void;

  private config: ShortcutConfig;
  private registeredAccelerator: string | null = null;
  private workbenchRegistered = false;
  private startupConflict = false;
  private initialized = false;

  constructor(options: GlobalShortcutManagerOptions) {
    this.store = options.store;
    this.adapter = options.adapter;
    this.onQuickAsk = options.onQuickAsk;
    this.onToggleWorkbench = options.onToggleWorkbench;
    this.workbenchAccelerator =
      options.workbenchAccelerator === undefined
        ? DEFAULT_WORKBENCH_ACCELERATOR
        : options.workbenchAccelerator;
    this.platform = options.platform ?? process.platform;
    this.skipOsRegistration = Boolean(options.skipOsRegistration);
    this.onChange = options.onChange;
    this.config = this.store.get();
  }

  private safeRegister(accelerator: string, callback: () => void): boolean {
    if (this.skipOsRegistration) {
      return true;
    }
    try {
      return Boolean(this.adapter.register(accelerator, callback));
    } catch {
      return false;
    }
  }

  private safeUnregister(accelerator: string): void {
    if (this.skipOsRegistration) {
      return;
    }
    try {
      this.adapter.unregister(accelerator);
    } catch {
      // Best-effort cleanup
    }
  }

  private ensureWorkbenchShortcutRegistered(): void {
    if (!this.workbenchAccelerator || !this.onToggleWorkbench || this.workbenchRegistered) {
      return;
    }
    if (this.registeredAccelerator === this.workbenchAccelerator) {
      return;
    }
    this.workbenchRegistered = this.safeRegister(this.workbenchAccelerator, this.onToggleWorkbench);
  }

  private unregisterWorkbenchShortcut(): void {
    if (!this.workbenchAccelerator || !this.workbenchRegistered) {
      return;
    }
    this.safeUnregister(this.workbenchAccelerator);
    this.workbenchRegistered = false;
  }

  initialize(): ShortcutStateSnapshot {
    if (this.initialized) {
      return this.getState();
    }
    this.initialized = true;
    this.config = this.store.get();
    this.startupConflict = false;
    this.registeredAccelerator = null;

    if (this.config.enabled && this.config.quickAskAccelerator) {
      const target = this.config.quickAskAccelerator;
      if (target !== this.workbenchAccelerator) {
        this.ensureWorkbenchShortcutRegistered();
      }
      const ok = this.safeRegister(target, this.onQuickAsk);
      if (ok) {
        this.registeredAccelerator = target;
      } else {
        this.startupConflict = true;
      }
    } else {
      this.ensureWorkbenchShortcutRegistered();
    }

    return this.getState();
  }

  getState(): ShortcutStateSnapshot {
    const activeAccel = this.config.enabled ? this.config.quickAskAccelerator : null;
    const displayLabel = activeAccel ? formatAcceleratorForDisplay(activeAccel, this.platform) : "";
    const readableLabel = activeAccel ? formatAcceleratorReadable(activeAccel, this.platform) : "";
    const workbenchAccel =
      this.workbenchAccelerator && this.registeredAccelerator !== this.workbenchAccelerator
        ? this.workbenchAccelerator
        : null;

    return {
      quickAskAccelerator: this.config.quickAskAccelerator,
      enabled: this.config.enabled,
      registeredAccelerator: this.registeredAccelerator,
      registered: Boolean(
        this.config.enabled &&
          this.registeredAccelerator &&
          this.registeredAccelerator === this.config.quickAskAccelerator,
      ),
      startupConflict: this.startupConflict,
      displayLabel,
      readableLabel,
      defaultDisplayLabel: formatAcceleratorForDisplay(DEFAULT_QUICK_ASK_ACCELERATOR, this.platform),
      workbenchAccelerator: workbenchAccel,
      presets: SHORTCUT_PRESETS.map((preset) => ({
        ...preset,
        displayLabel: formatAcceleratorForDisplay(preset.accelerator, this.platform),
        readableLabel: formatAcceleratorReadable(preset.accelerator, this.platform),
      })),
      platform: this.platform,
    };
  }

  setQuickAskShortcut(input: ShortcutSetInput): ShortcutUpdateResult {
    const wantsDisable =
      input.enabled === false || (input.enabled === undefined && input.accelerator === null);

    if (wantsDisable) {
      const prevRegistered = this.registeredAccelerator;
      if (prevRegistered) {
        this.safeUnregister(prevRegistered);
        this.registeredAccelerator = null;
      }
      this.startupConflict = false;

      let preservedAccelerator: string | null = this.config.quickAskAccelerator;
      if (input.accelerator === null) {
        preservedAccelerator = null;
      } else if (typeof input.accelerator === "string" && input.accelerator.trim().length > 0) {
        const checked = validateAccelerator(input.accelerator);
        if (checked.valid && checked.normalized) {
          preservedAccelerator = checked.normalized;
        }
      }

      this.config = this.store.save({
        quickAskAccelerator: preservedAccelerator,
        enabled: false,
      });

      this.ensureWorkbenchShortcutRegistered();
      const state = this.getState();
      this.onChange?.(state);
      return { ok: true, state };
    }

    const candidate =
      typeof input.accelerator === "string"
        ? input.accelerator
        : this.config.quickAskAccelerator ?? DEFAULT_QUICK_ASK_ACCELERATOR;

    const validation = validateAccelerator(candidate);
    if (!validation.valid || !validation.normalized) {
      return {
        ok: false,
        invalid: true,
        error: validation.error ?? "Invalid shortcut.",
        errorZh: validation.errorZh ?? "快捷键格式无效。",
        errorEn: validation.errorEn ?? "Invalid shortcut.",
        state: this.getState(),
      };
    }

    const next = validation.normalized;

    // Idempotent no-op when already active and registered.
    if (
      this.config.enabled &&
      this.config.quickAskAccelerator === next &&
      this.registeredAccelerator === next
    ) {
      return { ok: true, state: this.getState() };
    }

    const prevRegistered = this.registeredAccelerator;
    const prevConfig: ShortcutConfig = { ...this.config };
    let yieldedWorkbench = false;

    // Coordinate with workbench default shortcut if the user explicitly picks it for Quick Ask.
    if (this.workbenchAccelerator && next === this.workbenchAccelerator && this.workbenchRegistered) {
      this.unregisterWorkbenchShortcut();
      yieldedWorkbench = true;
    }

    // Always unregister the previous Quick Ask accelerator before registering the next one.
    if (prevRegistered) {
      this.safeUnregister(prevRegistered);
      this.registeredAccelerator = null;
    }

    const registered = this.safeRegister(next, this.onQuickAsk);
    if (registered) {
      this.registeredAccelerator = next;
      this.startupConflict = false;
      this.config = this.store.save({
        quickAskAccelerator: next,
        enabled: true,
      });

      // If Quick Ask previously owned the workbench accelerator and moved off it, restore workbench shortcut.
      if (this.workbenchAccelerator && next !== this.workbenchAccelerator) {
        this.ensureWorkbenchShortcutRegistered();
      }

      const state = this.getState();
      this.onChange?.(state);
      return { ok: true, state };
    }

    // OS conflict detected — roll back cleanly to the previous working shortcut.
    let rolledBack = false;
    if (yieldedWorkbench) {
      this.ensureWorkbenchShortcutRegistered();
    }
    if (prevRegistered && prevRegistered !== next) {
      const restored = this.safeRegister(prevRegistered, this.onQuickAsk);
      if (restored) {
        this.registeredAccelerator = prevRegistered;
        rolledBack = true;
      } else {
        this.registeredAccelerator = null;
      }
    }
    this.config = prevConfig;

    const nextDisplay = formatAcceleratorForDisplay(next, this.platform);
    const prevDisplay =
      rolledBack && prevRegistered
        ? formatAcceleratorForDisplay(prevRegistered, this.platform)
        : null;

    const errorZh = prevDisplay
      ? `快捷键「${nextDisplay}」已被其他应用或系统占用，已回滚至「${prevDisplay}」。`
      : `快捷键「${nextDisplay}」已被其他应用或系统占用，请选择其他组合键。`;
    const errorEn = prevDisplay
      ? `Shortcut "${nextDisplay}" is already in use by another app or the OS. Rolled back to "${prevDisplay}".`
      : `Shortcut "${nextDisplay}" is already in use by another app or the OS. Please choose another combination.`;

    const state = this.getState();
    this.onChange?.(state);
    return {
      ok: false,
      conflict: true,
      rolledBack,
      error: errorEn,
      errorZh,
      errorEn,
      state,
    };
  }

  resetQuickAskShortcut(): ShortcutUpdateResult {
    return this.setQuickAskShortcut({
      accelerator: DEFAULT_QUICK_ASK_ACCELERATOR,
      enabled: true,
    });
  }

  dispose(): void {
    if (this.registeredAccelerator) {
      this.safeUnregister(this.registeredAccelerator);
      this.registeredAccelerator = null;
    }
    this.unregisterWorkbenchShortcut();
  }
}
