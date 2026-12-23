import React from "react";
import { Virtuoso } from "react-virtuoso";
import { encodeNode, type TranscriptNodeKey } from "../../state/timeline/transcriptNodes";

export const transcriptScrollerSelector = "[data-virtuoso-scroller]:not(.chat-process-virtual-rows)";
type Reveal = (key: string) => boolean;
const mountedWindows = new WeakMap<HTMLElement, Set<Reveal>>();

/** 外层先定位 Turn，过程窗口再挂载原 Item。两个窗口使用同一滚动区。 */
export function revealProcessRow(scroller: HTMLElement, key: TranscriptNodeKey): boolean {
  const encoded = encodeNode(key);
  for (const reveal of mountedWindows.get(scroller) ?? []) {
    if (reveal(encoded)) return true;
  }
  return false;
}

export function renderProcessRows<Row extends { id: string }>(rows: readonly Row[],
  members: (row: Row) => readonly TranscriptNodeKey[], render: (row: Row) => React.ReactNode): React.ReactNode {
  return rows.length > 16 ? <TranscriptProcessRows rows={rows} members={members} render={render} />
    : rows.map(row => <React.Fragment key={row.id}>{render(row)}</React.Fragment>);
}

function TranscriptProcessRows<Row extends { id: string }>({ rows, members, render }: {
  rows: readonly Row[];
  members: (row: Row) => readonly TranscriptNodeKey[];
  render: (row: Row) => React.ReactNode;
}) {
  const [scroller, setScroller] = React.useState<HTMLElement | null>(null);
  const windowRef = React.useRef<HTMLDivElement | null>(null);
  const attach = React.useCallback((node: HTMLDivElement | null) => {
    windowRef.current = node;
    setScroller(node?.closest<HTMLElement>(transcriptScrollerSelector) ?? null);
  }, []);
  React.useLayoutEffect(() => {
    if (!scroller) return;
    const windows = mountedWindows.get(scroller) ?? new Set<Reveal>();
    mountedWindows.set(scroller, windows);
    const reveal: Reveal = key => {
      const index = rows.findIndex(row => members(row).some(node => encodeNode(node) === key));
      if (index < 0) return false;
      const window = windowRef.current;
      if (!window) return false;
      const list = window.querySelector<HTMLElement>(":scope > .chat-process-virtual-rows > [data-viewport-type] > [data-testid=virtuoso-item-list]");
      const first = list?.firstElementChild as HTMLElement | null | undefined;
      const last = list?.lastElementChild as HTMLElement | null | undefined;
      if (!list || !first || !last) return true;
      const firstIndex = Number(first.dataset.itemIndex), lastIndex = Number(last.dataset.itemIndex);
      if (firstIndex <= index && index <= lastIndex) return false;
      // 使用虚拟列表本次渲染的前后留白估算坐标。节点挂载后由原锚点控制器精确对齐。
      const { top, bottom } = list.getBoundingClientRect();
      const rowStart = first.getBoundingClientRect().top, rowEnd = last.getBoundingClientRect().bottom;
      const target = index < firstIndex
        ? top + (rowStart - top) * (index + 0.5) / firstIndex
        : rowEnd + (bottom - rowEnd) * (index - lastIndex - 0.5) / (rows.length - 1 - lastIndex);
      scroller.scrollTop += target - scroller.getBoundingClientRect().top - scroller.clientHeight / 2;
      return true;
    };
    windows.add(reveal);
    return () => { windows.delete(reveal); };
  }, [scroller, rows, members]);
  return <div ref={attach} className="chat-process-virtual-window">
    {scroller ? <Virtuoso
      className="chat-process-virtual-rows" customScrollParent={scroller}
      data={rows} computeItemKey={(_, row) => row.id}
      initialItemCount={1} defaultItemHeight={26}
      itemContent={(_, row) => render(row)}
    /> : null}
  </div>;
}
