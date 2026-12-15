import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

export const DEFAULT_WINDOW_WIDTH = 1440;
export const DEFAULT_WINDOW_HEIGHT = 920;
export const MIN_WINDOW_WIDTH = 960;
export const MIN_WINDOW_HEIGHT = 640;

export interface DisplayWorkArea {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface WindowBoundsState {
  x?: number;
  y?: number;
  width: number;
  height: number;
  isMaximized: boolean;
}

export interface WindowBoundsDefaults {
  width?: number;
  height?: number;
  minWidth?: number;
  minHeight?: number;
}

function isFiniteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function isValidWorkArea(area: DisplayWorkArea): boolean {
  return (
    isFiniteNumber(area.x) &&
    isFiniteNumber(area.y) &&
    isFiniteNumber(area.width) &&
    isFiniteNumber(area.height) &&
    area.width > 0 &&
    area.height > 0
  );
}

function intersectionArea(
  rect: { x: number; y: number; width: number; height: number },
  area: DisplayWorkArea,
): number {
  const left = Math.max(rect.x, area.x);
  const right = Math.min(rect.x + rect.width, area.x + area.width);
  const top = Math.max(rect.y, area.y);
  const bottom = Math.min(rect.y + rect.height, area.y + area.height);
  if (right <= left || bottom <= top) {
    return 0;
  }
  return (right - left) * (bottom - top);
}

function centerDistanceSq(
  rect: { x: number; y: number; width: number; height: number },
  area: DisplayWorkArea,
): number {
  const rcx = rect.x + rect.width / 2;
  const rcy = rect.y + rect.height / 2;
  const acx = area.x + area.width / 2;
  const acy = area.y + area.height / 2;
  const dx = rcx - acx;
  const dy = rcy - acy;
  return dx * dx + dy * dy;
}

function selectTargetDisplay(
  rect: { x: number; y: number; width: number; height: number },
  displays: DisplayWorkArea[],
): DisplayWorkArea {
  let best = displays[0];
  let bestArea = -1;
  for (const display of displays) {
    const overlap = intersectionArea(rect, display);
    if (overlap > bestArea) {
      bestArea = overlap;
      best = display;
    }
  }
  if (bestArea > 0) {
    return best;
  }

  let nearest = displays[0];
  let nearestDist = Number.POSITIVE_INFINITY;
  for (const display of displays) {
    const dist = centerDistanceSq(rect, display);
    if (dist < nearestDist) {
      nearestDist = dist;
      nearest = display;
    }
  }
  return nearest;
}

function clampDimension(desired: number, minVal: number, maxVal: number): number {
  const effectiveMin = Math.min(minVal, maxVal);
  return Math.round(Math.min(Math.max(desired, effectiveMin), maxVal));
}

/**
 * Clamp a saved window state into the available display work areas.
 * Handles disconnected external monitors, oversized saved bounds, and invalid fields.
 */
export function clampWindowBounds(
  saved: Partial<WindowBoundsState> | null | undefined,
  displays: DisplayWorkArea[],
  defaults: WindowBoundsDefaults = {},
): WindowBoundsState {
  const defaultWidth = defaults.width ?? DEFAULT_WINDOW_WIDTH;
  const defaultHeight = defaults.height ?? DEFAULT_WINDOW_HEIGHT;
  const minWidth = defaults.minWidth ?? MIN_WINDOW_WIDTH;
  const minHeight = defaults.minHeight ?? MIN_WINDOW_HEIGHT;

  const rawWidth = isFiniteNumber(saved?.width) && saved.width > 0 ? saved.width : defaultWidth;
  const rawHeight = isFiniteNumber(saved?.height) && saved.height > 0 ? saved.height : defaultHeight;
  const baseWidth = Math.round(Math.max(rawWidth, minWidth));
  const baseHeight = Math.round(Math.max(rawHeight, minHeight));
  const isMaximized = saved?.isMaximized === true;
  const hasPosition = isFiniteNumber(saved?.x) && isFiniteNumber(saved?.y);

  const validDisplays = displays.filter(isValidWorkArea);
  if (validDisplays.length === 0) {
    return hasPosition
      ? {
          x: Math.round(saved!.x!),
          y: Math.round(saved!.y!),
          width: baseWidth,
          height: baseHeight,
          isMaximized,
        }
      : {
          width: baseWidth,
          height: baseHeight,
          isMaximized,
        };
  }

  if (!hasPosition) {
    const primary = validDisplays[0];
    return {
      width: clampDimension(baseWidth, minWidth, primary.width),
      height: clampDimension(baseHeight, minHeight, primary.height),
      isMaximized,
    };
  }

  const savedRect = {
    x: saved!.x!,
    y: saved!.y!,
    width: baseWidth,
    height: baseHeight,
  };
  const target = selectTargetDisplay(savedRect, validDisplays);
  const clampedWidth = clampDimension(baseWidth, minWidth, target.width);
  const clampedHeight = clampDimension(baseHeight, minHeight, target.height);

  const maxX = target.x + Math.max(0, target.width - clampedWidth);
  const maxY = target.y + Math.max(0, target.height - clampedHeight);
  const clampedX = Math.round(Math.min(Math.max(savedRect.x, target.x), maxX));
  const clampedY = Math.round(Math.min(Math.max(savedRect.y, target.y), maxY));

  return {
    x: clampedX,
    y: clampedY,
    width: clampedWidth,
    height: clampedHeight,
    isMaximized,
  };
}

export function loadWindowState(
  filePath: string,
  displays: DisplayWorkArea[],
  defaults: WindowBoundsDefaults = {},
): WindowBoundsState {
  try {
    const raw = fs.readFileSync(filePath, "utf8");
    const parsed = JSON.parse(raw) as Partial<WindowBoundsState>;
    if (!parsed || typeof parsed !== "object") {
      return clampWindowBounds(null, displays, defaults);
    }
    return clampWindowBounds(parsed, displays, defaults);
  } catch {
    return clampWindowBounds(null, displays, defaults);
  }
}

export function saveWindowState(filePath: string, state: WindowBoundsState): void {
  const normalized: WindowBoundsState = {
    ...(isFiniteNumber(state.x) && isFiniteNumber(state.y)
      ? { x: Math.round(state.x), y: Math.round(state.y) }
      : {}),
    width: Math.round(Math.max(1, isFiniteNumber(state.width) ? state.width : DEFAULT_WINDOW_WIDTH)),
    height: Math.round(Math.max(1, isFiniteNumber(state.height) ? state.height : DEFAULT_WINDOW_HEIGHT)),
    isMaximized: Boolean(state.isMaximized),
  };

  const dir = path.dirname(filePath);
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  const tmpPath = `${filePath}.${process.pid}.${crypto.randomBytes(4).toString("hex")}.tmp`;
  fs.writeFileSync(tmpPath, JSON.stringify(normalized, null, 2) + "\n", { mode: 0o600 });
  fs.renameSync(tmpPath, filePath);
}
