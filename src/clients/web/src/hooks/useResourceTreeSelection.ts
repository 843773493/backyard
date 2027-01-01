import { useLayoutEffect, useRef, useState, type KeyboardEvent, type MouseEvent, type RefObject } from "react";
import { t } from "../../../shared/core/i18n/index.js";
import {
  emptySelection, orderedTreeKeys, reconcileSelection, selectTreeRows, type TreeRow,
} from "../../../shared/core/treeSelection";

export const treeCommand = (event: { ctrlKey: boolean; metaKey: boolean }) =>
  /Mac|iPhone|iPad/.test(globalThis.navigator?.platform ?? "") ? event.metaKey : event.ctrlKey;

// 只按实际焦点查找挂载中的树，不保存最近视图或选区。
const treeUndo = new WeakMap<Element, (key?: string) => void>();
export function undoFocusedTree(focus: Element | null): boolean {
  if (!focus || focus.closest("input, textarea, [contenteditable=true], [role=dialog]")) return false;
  const tree = focus.closest('[role="tree"]');
  if (!tree) return false;
  const undo = treeUndo.get(tree);
  if (!undo) return false;
  undo(focus.closest<HTMLElement>("[data-selection-key]")?.dataset.selectionKey);
  return true;
}

export function useTreeUndo(ref: RefObject<HTMLElement>, undo: (key?: string) => void) {
  useLayoutEffect(() => {
    const tree = ref.current;
    if (!tree) return;
    treeUndo.set(tree, undo);
    return () => { treeUndo.delete(tree); };
  }, [ref, undo]);
}

export function useResourceTreeSelection<T extends TreeRow>(
  rows: readonly T[], report: (message: string) => void,
  options: {
    reveal?: (row: T) => void;
    expand?: (row: T) => void;
    rename?: (row: T) => void;
    cancel?: () => boolean;
    open?: (row: T) => void;
    partial?: boolean;
  } = {},
) {
  const [selection, setSelection] = useState(emptySelection);
  const current = reconcileSelection(rows, selection);
  useLayoutEffect(() => { if (selection !== current) setSelection(current); }, [current, selection]);
  const waiting = useRef<string>();
  const byKey = new Map(rows.map(row => [row.key, row]));
  const select = (key: string, mode: Parameters<typeof selectTreeRows>[3]) => {
    const next = selectTreeRows(rows, current, key, mode);
    if (typeof next === "string") { report(t(`tree.${next}`)); return; }
    setSelection(next);
    if (mode !== "focus") report(mode === "all" && options.partial
      ? t("tree.partial") : t("tree.count", next.keys.size));
  };
  const snapshot = (key: string) => orderedTreeKeys(rows, current, key).map(id => byKey.get(id)!);
  const focus = (source: HTMLElement, row: T) => {
    const tree = source.closest('[role="tree"]');
    const visible = tree?.querySelector<HTMLElement>(`[data-selection-key="${CSS.escape(row.key)}"]`);
    if (visible) { visible.focus(); visible.scrollIntoView({ block: "nearest" }); }
    else { waiting.current = row.key; options.reveal?.(row); }
  };
  const interactive = (target: EventTarget) => (target as HTMLElement).closest?.("input, textarea, [contenteditable=true]");
  const keyboard = (event: KeyboardEvent<HTMLElement>, row: T) => {
    if (event.defaultPrevented || event.nativeEvent.isComposing || interactive(event.target) || event.altKey) return;
    const key = event.key;
    const command = treeCommand(event);
    const index = rows.indexOf(row);
    let destination: T | undefined;
    if (command && key.toLowerCase() === "a") select(row.key, "all");
    else if (key === "Escape") {
      if (!options.cancel?.()) setSelection({ ...emptySelection, focus: row.key });
    } else if (key === "ArrowUp" || key === "ArrowDown") destination = rows[index + (key === "ArrowUp" ? -1 : 1)];
    else if (key === "ArrowLeft" || key === "ArrowRight") {
      const right = key === "ArrowRight";
      if (row.expanded === !right) options.expand?.(row);
      else if (!right && row.parent) destination = byKey.get(row.parent);
      else if (right && rows[index + 1]?.parent === row.key) destination = rows[index + 1];
    } else if (key === " " && !event.repeat) select(row.key, "toggle");
    else if (key === "F2" && snapshot(row.key).length === 1 && options.rename) {
      select(row.key, "focus");
      options.rename(row);
    }
    else if (key === "Enter" && options.open) options.open(row);
    else if (key === "ContextMenu" || (key === "F10" && event.shiftKey)) {
      const bounds = event.currentTarget.getBoundingClientRect();
      event.currentTarget.dispatchEvent(new MouseEvent("contextmenu", {
        bubbles: true, cancelable: true, clientX: bounds.left + 12, clientY: bounds.bottom,
      }));
    } else return;
    event.preventDefault();
    event.stopPropagation();
    if (destination) {
      select(destination.key, event.shiftKey ? command ? "extend" : "range" : "focus");
      focus(event.currentTarget, destination);
    }
  };
  function bind(key: string) {
    const row = byKey.get(key);
    if (!row) return {};
    return {
      "data-selection-key": key,
      "data-selected": current.keys.has(key) || undefined,
      "data-focused": current.focus === key || undefined,
      tabIndex: (current.focus ?? rows[0]?.key) === key ? 0 : -1,
      onKeyDownCapture: (event: KeyboardEvent<HTMLElement>) => keyboard(event, row),
      onContextMenuCapture: () => select(key, "focus"),
      onClickCapture: (event: MouseEvent<HTMLElement>) => {
        if (interactive(event.target)) return;
        if ((event.target as Element).closest(".files-tree-chevron, .session-resource-expand-toggle .session-status-icon, .row-end-action")) return;
        const command = treeCommand(event);
        if (command || event.shiftKey) {
          event.preventDefault();
          event.stopPropagation();
          select(key, event.shiftKey ? command ? "extend" : "range" : "toggle");
        } else {
          select(key, "single");
        }
      },
      onDoubleClickCapture: (event: MouseEvent<HTMLElement>) => {
        if (treeCommand(event) || event.shiftKey) { event.stopPropagation(); event.preventDefault(); }
      },
    };
  }
  function mounted(element: HTMLElement | null) {
    if (element && waiting.current && waiting.current === element.dataset.selectionKey) {
      waiting.current = undefined;
      element.focus({ preventScroll: true });
    }
  }
  return { bind, mounted, snapshot, select, selected: current.keys, focus: current.focus };
}
