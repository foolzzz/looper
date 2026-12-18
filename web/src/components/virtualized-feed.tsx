import { useCallback, useEffect, useState, type ReactNode } from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import { useWorkConversationStore } from "@/lib/use-work-conversation-state";

export const VIRTUALIZE_ROW_THRESHOLD = 40;
const DEFAULT_ROW_ESTIMATE_PX = 96;
const DEFAULT_ROW_GAP_PX = 16;
const DEFAULT_OVERSCAN = 6;

interface VirtualizedFeedWindowProps<T> {
  items: readonly T[];
  getKey: (item: T, index: number) => string;
  scrollElement: HTMLDivElement;
  threadKey: string;
  renderItem: (item: T, index: number) => ReactNode;
  estimateSize: number;
  gap: number;
  overscan: number;
}

function VirtualizedFeedWindow<T>({
  items,
  getKey,
  scrollElement,
  threadKey,
  renderItem,
  estimateSize,
  gap,
  overscan,
}: VirtualizedFeedWindowProps<T>) {
  const store = useWorkConversationStore();
  const sizeMap = store.rowSizes(threadKey);

  const virtualizer = useVirtualizer({
    count: items.length,
    getScrollElement: () => scrollElement,
    getItemKey: (index) => getKey(items[index], index),
    estimateSize: (index) => {
      const item = items[index];
      if (item === undefined) return estimateSize;
      return sizeMap.get(getKey(item, index)) ?? estimateSize;
    },
    overscan,
    gap,
    initialRect: {
      width: scrollElement.clientWidth || 600,
      height: scrollElement.clientHeight,
    },
  });

  const measureRow = useCallback(
    (node: HTMLDivElement | null) => {
      if (!node) return;
      const itemKey = node.dataset.virtualRowKey;
      const height = node.getBoundingClientRect().height;
      if (itemKey && height > 0) {
        store.rememberRowSize(threadKey, itemKey, height);
      }
      virtualizer.measureElement(node);
    },
    [store, threadKey, virtualizer],
  );

  const virtualItems = virtualizer.getVirtualItems();

  return (
    <div
      data-virtualized="true"
      data-virtualized-count={items.length}
      style={{
        height: `${virtualizer.getTotalSize()}px`,
        position: "relative",
        width: "100%",
      }}
    >
      {virtualItems.map((virtualRow) => {
        const item = items[virtualRow.index];
        if (item === undefined) return null;
        const itemKey = getKey(item, virtualRow.index);
        return (
          <div
            key={virtualRow.key}
            data-index={virtualRow.index}
            data-virtual-row-key={itemKey}
            ref={measureRow}
            style={{
              position: "absolute",
              top: 0,
              left: 0,
              width: "100%",
              transform: `translateY(${virtualRow.start}px)`,
            }}
          >
            {renderItem(item, virtualRow.index)}
          </div>
        );
      })}
    </div>
  );
}

/**
 * Switches automatically from light direct DOM rendering (<= 40 items) to `@tanstack/react-virtual`
 * windowed rendering (> 40 items) while preserving per-thread measured row sizes across switches.
 */
export function VirtualizedFeedList<T>({
  items,
  getKey,
  scrollElement,
  threadKey,
  renderItem,
  estimateSize = DEFAULT_ROW_ESTIMATE_PX,
  gap = DEFAULT_ROW_GAP_PX,
  overscan = DEFAULT_OVERSCAN,
}: {
  items: readonly T[];
  getKey: (item: T, index: number) => string;
  scrollElement: HTMLDivElement | null;
  threadKey: string;
  renderItem: (item: T, index: number) => ReactNode;
  estimateSize?: number;
  gap?: number;
  overscan?: number;
}) {
  const [hasViewportHeight, setHasViewportHeight] = useState(
    () => Boolean(scrollElement && scrollElement.clientHeight > 0),
  );

  useEffect(() => {
    if (!scrollElement) {
      setHasViewportHeight(false);
      return;
    }
    const check = () => {
      const next = scrollElement.clientHeight > 0;
      setHasViewportHeight((prev) => (prev === next ? prev : next));
    };
    check();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(check);
    observer.observe(scrollElement);
    return () => observer.disconnect();
  }, [scrollElement]);

  const shouldVirtualize = items.length > VIRTUALIZE_ROW_THRESHOLD && scrollElement !== null && hasViewportHeight;

  if (!shouldVirtualize) {
    return <>{items.map((item, index) => renderItem(item, index))}</>;
  }

  return (
    <VirtualizedFeedWindow
      items={items}
      getKey={getKey}
      scrollElement={scrollElement}
      threadKey={threadKey}
      renderItem={renderItem}
      estimateSize={estimateSize}
      gap={gap}
      overscan={overscan}
    />
  );
}
