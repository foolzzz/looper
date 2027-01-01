export type TaskBoardViewMode = "list" | "board";

export interface TaskBoardViewState {
  viewMode: TaskBoardViewMode;
  projectId: string;
  botId: string;
  needsYouOnly: boolean;
  includeDone: boolean;
  search: string;
  scrollTop: number;
  focusedTaskId: string | null;
  doneExpanded: boolean;
}

const STORAGE_KEY = "looper.taskBoard.state.v1";

export const DEFAULT_TASK_BOARD_STATE: TaskBoardViewState = {
  viewMode: "board",
  projectId: "",
  botId: "",
  needsYouOnly: false,
  includeDone: false,
  search: "",
  scrollTop: 0,
  focusedTaskId: null,
  doneExpanded: false,
};

let memoryState: TaskBoardViewState = { ...DEFAULT_TASK_BOARD_STATE };

export function loadTaskBoardState(): TaskBoardViewState {
  try {
    if (typeof window !== "undefined" && window.sessionStorage) {
      const raw = window.sessionStorage.getItem(STORAGE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw) as Partial<TaskBoardViewState>;
        memoryState = {
          ...DEFAULT_TASK_BOARD_STATE,
          ...parsed,
          viewMode: parsed.viewMode === "list" ? "list" : "board",
          scrollTop: typeof parsed.scrollTop === "number" && Number.isFinite(parsed.scrollTop) ? Math.max(0, parsed.scrollTop) : 0,
        };
        return { ...memoryState };
      }
    }
  } catch {
    // Fall back to in-memory copy when sessionStorage is unavailable.
  }
  return { ...memoryState };
}

export function saveTaskBoardState(partial: Partial<TaskBoardViewState>): TaskBoardViewState {
  const next: TaskBoardViewState = {
    ...memoryState,
    ...partial,
  };
  memoryState = next;
  try {
    if (typeof window !== "undefined" && window.sessionStorage) {
      window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(next));
    }
  } catch {
    // Ignore quota / privacy mode errors.
  }
  return { ...next };
}

export function resetTaskBoardState(): void {
  memoryState = { ...DEFAULT_TASK_BOARD_STATE };
  try {
    if (typeof window !== "undefined" && window.sessionStorage) {
      window.sessionStorage.removeItem(STORAGE_KEY);
    }
  } catch {
    // Ignore.
  }
}
