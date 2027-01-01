import { useEffect, useRef, useState, type DragEvent } from "react";

/** 拖影交给宿主合成。保留到下一帧，单项用原生行。 */
export function showTreeDragCount(event: DragEvent<HTMLElement>, count: number) {
  if (count < 2) return;
  const element = event.currentTarget;
  const badge = element.ownerDocument.createElement("span");
  badge.className = "tree-drag-count";
  badge.textContent = String(count);
  badge.setAttribute("aria-hidden", "true");
  element.closest('[role="tree"]')!.append(badge);
  event.dataTransfer.setDragImage(badge, 12, 12);
  element.ownerDocument.defaultView!.requestAnimationFrame(() => badge.remove());
}

export function useTreeDrop() {
  const last = useRef<{ element: HTMLElement; key: string; timer?: number; frame?: number; y: number }>();
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(new Set());
  const leave = () => {
    const hit = last.current;
    if (!hit) return;
    const view = hit.element.ownerDocument.defaultView!;
    view.clearTimeout(hit.timer);
    if (hit.frame !== undefined) view.cancelAnimationFrame(hit.frame);
    last.current = undefined;
  };
  const clear = () => { leave(); setExpanded(current => current.size ? new Set() : current); };
  useEffect(() => leave, []);
  const over = (event: DragEvent<HTMLElement>, key: string, expand?: string) => {
    const element = event.currentTarget;
    if (last.current?.key === key && last.current.element === element) {
      last.current.y = event.clientY;
      return;
    }
    leave();
    const view = element.ownerDocument.defaultView!;
    const hit: NonNullable<typeof last.current> = { key, element, y: event.clientY };
    last.current = hit;
    if (expand) hit.timer = view.setTimeout(() => {
      if (element.isConnected && last.current === hit) setExpanded(current => new Set([...current, expand]));
    }, 600);
    let container: HTMLElement | null = (event.target as HTMLElement | undefined)?.closest?.<HTMLElement>("[data-drop-directory]") ?? element;
    while (container && !(container.scrollHeight > container.clientHeight
      && /auto|scroll/.test(view.getComputedStyle(container).overflowY))) container = container.parentElement;
    if (!container) return;
    const scroll = () => {
      if (!element.isConnected || last.current !== hit || !container) return;
      const bounds = container.getBoundingClientRect();
      const offset = hit.y < bounds.top + 24 ? -10 : hit.y > bounds.bottom - 24 ? 10 : 0;
      if (offset) container.scrollTop += offset;
      hit.frame = view.requestAnimationFrame(scroll);
    };
    hit.frame = view.requestAnimationFrame(scroll);
  };
  const matches = (event: DragEvent<HTMLElement>, key: string) => {
    const element = event.currentTarget;
    if (last.current?.element !== element || last.current.key !== key || !element.isConnected) return false;
    const root = element.getRootNode() as Document | ShadowRoot;
    return element.contains(root.elementFromPoint(event.clientX, event.clientY));
  };
  return { over, matches, clear, leave, expanded };
}
