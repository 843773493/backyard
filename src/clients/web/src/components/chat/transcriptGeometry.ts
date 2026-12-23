import { encodeNode, type ReadingAnchor, type TranscriptNodeKey } from "../../state/timeline/transcriptNodes";

/** 只量已挂载的历史节点；工具卡使用标题中的调用位置，忽略卡内归并的后到结果。 */
export function transcriptForkUpperBound(scroller: HTMLElement, y: number, tailIndex: number | undefined) {
  const viewport = scroller.getBoundingClientRect();
  if (y < viewport.top || y > viewport.bottom) return;
  const last = [...scroller.querySelectorAll<HTMLElement>("[data-index]")]
    .findLast(row => row.closest("[data-virtuoso-scroller]") === scroller);
  if (last && Number(last.dataset.index) !== tailIndex && y > last.getBoundingClientRect().bottom) return;
  let candidate: { element: HTMLElement; selection?: { upperBoundItemId: string } | { turnId: string }; top: number } | undefined;
  for (const element of scroller.querySelectorAll<HTMLElement>("[data-transcript-node], .chat-virtual-item[aria-busy=true]")) {
    const rect = element.getBoundingClientRect();
    if (rect.top > y || !intersectsTranscriptViewport(scroller, element, rect, viewport)) continue;
    const node = element.dataset.transcriptNode;
    const key = node ? JSON.parse(node) as TranscriptNodeKey : undefined;
    if (key?.slot === "tool_output" || element.closest(".chat-tool-details")) continue;
    const selection = key?.source_ref.kind === "item" ? { upperBoundItemId: key.source_ref.id }
      : key?.source_ref.kind === "turn" && key.slot === "user" ? { turnId: key.source_ref.id } : undefined;
    if (!selection && key && key.source_ref.kind !== "stream") continue;
    if (!candidate || rect.top >= candidate.top) {
      candidate = { element, selection, top: rect.top };
    }
  }
  return candidate?.selection ? { element: candidate.element, selection: candidate.selection } : undefined;
}

/** DOM 只保存测量坐标；业务成员仍由原投影持有。 */
export function findTranscriptNode(scroller: HTMLElement, key: TranscriptNodeKey): { element: HTMLElement; ancestor: boolean; pending?: string } | undefined {
  const encoded = encodeNode(key);
  const elements = [...scroller.querySelectorAll<HTMLElement>("[data-transcript-node]")];
  const exact = elements.find(element => element.dataset.transcriptNode === encoded && element.getBoundingClientRect().height > 0);
  if (exact) return { element: exact, ancestor: false, ...(exact.dataset.transcriptPending ? {pending:exact.dataset.transcriptPending} : {}) };
  const ancestor = elements.reverse().find(element => element.getAttribute("aria-expanded") === "false" && element.dataset.transcriptMembers
    && (JSON.parse(element.dataset.transcriptMembers) as TranscriptNodeKey[]).some(member => encodeNode(member) === encoded)
    && element.getBoundingClientRect().height > 0);
  return ancestor ? { element: ancestor, ancestor: true } : undefined;
}

const CONTENT_BLOCKS = "p, pre, li, blockquote, h1, h2, h3, h4, table, img";
function contentBlocks(element: HTMLElement): HTMLElement[] {
  return [...element.querySelectorAll<HTMLElement>(CONTENT_BLOCKS)].filter(block =>
    block.closest("[data-transcript-node]") === element
    && !block.parentElement?.closest(CONTENT_BLOCKS)?.closest("[data-transcript-node]")?.isSameNode(element));
}
export function anchorContentPoint(element: HTMLElement, position: ReadingAnchor["content_position"]): number {
  const blocks = contentBlocks(element);
  const block = blocks[position.block] ?? element;
  return block.getBoundingClientRect().top + Math.min(Math.max(0, position.offset_px), block.getBoundingClientRect().height);
}

/** 工具详情可以嵌套在多个独立滚动的折叠区内；逐层露出目标，再由 transcript 对齐外层。 */
export function revealNestedTranscriptNode(scroller: HTMLElement, element: HTMLElement): void {
  for (let pane = element.parentElement; pane && pane !== scroller; pane = pane.parentElement) {
    if (pane.scrollHeight <= pane.clientHeight || !/^(auto|scroll)$/.test(getComputedStyle(pane).overflowY)) continue;
    const viewportTop = pane.getBoundingClientRect().top + pane.clientTop;
    const { top, height } = element.getBoundingClientRect();
    const lastVisibleTop = viewportTop + pane.clientHeight - Math.min(height, pane.clientHeight);
    const delta = top - Math.min(lastVisibleTop, Math.max(top, viewportTop));
    if (Math.abs(delta) > 0.5) pane.scrollTop += delta;
  }
}

export function captureReadingAnchor(scroller: HTMLElement, root = scroller): ReadingAnchor | null {
  const viewport = scroller.getBoundingClientRect();
  const visible = [...root.querySelectorAll<HTMLElement>("[data-transcript-node]")].flatMap(element => {
    if (element.dataset.transcriptPending) return [];
    const rect = element.getBoundingClientRect();
    return rect.height > 0 && rect.top + rect.height > viewport.top && rect.top < viewport.bottom ? [{element,rect}] : [];
  });
  // 先选基准线上的最内层节点，仅对候选量嵌套滚动裁剪。
  const candidates = visible.filter(({rect}) => rect.top <= viewport.top + 1).reverse();
  candidates.push(...visible.filter(({rect}) => rect.top > viewport.top + 1));
  const element = candidates.find(({element,rect}) => intersectsTranscriptViewport(scroller,element,rect,viewport))?.element;
  if (!element?.dataset.transcriptNode) return null;
  const blocks = contentBlocks(element);
  const blockIndex = Math.max(0, blocks.findIndex(block => block.getBoundingClientRect().bottom > viewport.top));
  const block = blocks[blockIndex] ?? element;
  const offset = Math.min(Math.max(0, viewport.top - block.getBoundingClientRect().top), block.getBoundingClientRect().height);
  return { node_key: JSON.parse(element.dataset.transcriptNode) as TranscriptNodeKey,
    content_position: { block: blockIndex, offset_px: offset },
    viewport_offset_px: block.getBoundingClientRect().top + offset - viewport.top };
}

/** 回收正文前才测量，焦点与文本选区即使暂时在视口外也保留。 */
export function readingProcessItems(scroller: HTMLElement, root: HTMLElement): Set<string> {
  const viewport = scroller.getBoundingClientRect();
  const tree = root.getRootNode();
  const focused = tree instanceof ShadowRoot ? tree.activeElement : root.ownerDocument.activeElement;
  const selection = root.ownerDocument.getSelection();
  const range = selection && !selection.isCollapsed && selection.rangeCount ? selection.getRangeAt(0) : undefined;
  const result = new Set<string>();
  for (const element of root.querySelectorAll<HTMLElement>("[data-transcript-node]")) {
    const key = JSON.parse(element.dataset.transcriptNode!) as TranscriptNodeKey;
    if (key.source_ref.kind !== "item" || !element.closest(".chat-thinking-body")) continue;
    if (focused && element.contains(focused) || range?.intersectsNode(element)
      || intersectsTranscriptViewport(scroller, element, element.getBoundingClientRect(), viewport)) {
      result.add(key.source_ref.id);
      // 工具卡上的参数和结果共享一次展开，保护可见卡片的两个来源。
      if (element.matches(".chat-tool-summary") && element.dataset.transcriptMembers) {
        for (const member of JSON.parse(element.dataset.transcriptMembers) as TranscriptNodeKey[]) {
          if (member.source_ref.kind === "item") result.add(member.source_ref.id);
        }
      }
    }
  }
  return result;
}

/** DOM 只交回实际渲染中声明的祖先链，不判断祖先能否持久化。 */
export function transcriptNodeAncestors(scroller: HTMLElement, key: TranscriptNodeKey): TranscriptNodeKey[] {
  const parents = new Map([...scroller.querySelectorAll<HTMLElement>("[data-transcript-node]")]
    .filter(node => node.dataset.transcriptParent).map(node => [node.dataset.transcriptNode, node.dataset.transcriptParent!]));
  const ancestors: TranscriptNodeKey[] = [];
  let parent = parents.get(encodeNode(key));
  while (parent) {
    ancestors.push(JSON.parse(parent) as TranscriptNodeKey);
    parent = parents.get(parent);
  }
  return ancestors;
}

export function intersectsTranscriptViewport(scroller: HTMLElement, element: HTMLElement,
  rect = element.getBoundingClientRect(), viewport = scroller.getBoundingClientRect()): boolean {
  let top = viewport.top, bottom = viewport.bottom;
  for (let parent = element.parentElement; parent && parent !== scroller; parent = parent.parentElement) {
    if (parent.scrollHeight <= parent.clientHeight || !/^(auto|scroll|hidden|clip)$/.test(getComputedStyle(parent).overflowY)) continue;
    const clip = parent.getBoundingClientRect();
    top = Math.max(top, clip.top + parent.clientTop);
    bottom = Math.min(bottom, clip.top + parent.clientTop + parent.clientHeight);
  }
  return rect.height > 0 && bottom > top && rect.top + rect.height > top && rect.top < bottom;
}
