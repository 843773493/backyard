import React from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import type { TimelineItem } from "../../state/timeline/timelineTypes";
import type { QuickForkDestination } from "../../types/frontend";
import { copyTextToClipboard } from "../../utils/clipboard";
import type { ContextContentReferenceDTO } from "../../types/protocol_generated/backyard/workspace/v2/public";
import type { AttachmentRef } from "../../types/backend";
import { terminalToolTarget } from "../../state/display/toolDisplay";

export interface ChatItemMenuAction {
  id: string;
  label: string;
  tooltip: string;
  enabled?: boolean;
  checked?: boolean;
  separatorBefore?: boolean;
  decoration?: { icon: string; tone?: "control" | "warning" | "danger" };
  run: () => void | Promise<void>;
}

export interface ChatItemTarget {
  itemIds?: Array<{ id: string; kind: string }>;
  terminal?: ReturnType<typeof terminalToolTarget>;
  contextSources?: Array<{ reference: ContextContentReferenceDTO; name: string; detail?: string }>;
  messageId?: string;
}
type ChatItemOwner = { sessionId: string; threadId: string };
export const ChatItemOwnerContext = React.createContext<ChatItemOwner | null>(null);
export const OpenChatItemContentContext = React.createContext<((target: ChatItemTarget & ChatItemOwner, contentName?: string) => void) | null>(null);
export const ContextNoticeContinuationContext = React.createContext<((cursor: string) => Promise<void>) | null>(null);

type ToolItemPart = "tool_call" | "tool_result";

/** 参数和结果分别使用自己的 Item；整卡沿原来源组定位。 */
export function responseItemTarget(item: TimelineItem, part?: ToolItemPart): ChatItemTarget | undefined {
  const sources = part ? item.responseSources?.filter(source => source.kind === part) : item.responseSources;
  if (!sources?.at(-1)?.source.item_id) return undefined;
  const seen = new Set<string>();
  const terminal = terminalToolTarget(item);
  return { ...(terminal ? { terminal } : {}), itemIds: sources.flatMap(part => {
    const id = part.source.item_id;
    if (!id || seen.has(id)) return [];
    seen.add(id);
    return [{ id, kind: part.kind }];
  }) };
}

export interface ChatItemMenuRequest {
  source: HTMLElement;
  target?: ChatItemTarget & ChatItemOwner;
  anchor: HTMLElement | { x: number; y: number };
  actions: readonly ChatItemMenuAction[];
  label?: string;
  compact?: boolean;
  submenus?: readonly { id: string; label: string; tooltip?: string; actions: readonly ChatItemMenuAction[] }[];
  onVisibilityChange?: (visible: boolean) => void;
}

export const ChatItemMenuContext = React.createContext<((request: ChatItemMenuRequest) => void) | null>(null);
export const TranscriptCodeMenuContext = React.createContext<{
  actions: () => ChatItemMenuAction[];
  target: () => ChatItemTarget | undefined;
} | null>(null);
export const TranscriptEditorContext = React.createContext<{
  openAttachment: (attachment: AttachmentRef) => Promise<void>;
  openCode: (source: string, language?: string) => Promise<void>;
} | null>(null);
export type ChatHoverRow = { label: string; value: string };
export type ChatHoverAction = { label: string; run: () => Promise<void> };
export const OpenModelRequestContext = React.createContext<((target: import("../../state/tokenUsage").ModelRequestTarget) => Promise<void>) | null>(null);
export const ChatHoverContext = React.createContext<((element: HTMLElement, rows: () => readonly ChatHoverRow[], position?: "side", action?: () => ChatHoverAction | undefined) => () => void) | null>(null);

/** 使用宿主原生 Hover；数据在打开时读取，不为计时每一跳重建浮层。 */
export function useChatHover(rows: readonly ChatHoverRow[], position?: "side", action?: ChatHoverAction) {
  const bind = React.useContext(ChatHoverContext);
  const latest = React.useRef(rows); latest.current = rows;
  const latestAction = React.useRef(action); latestAction.current = action;
  const [element, setElement] = React.useState<HTMLElement | null>(null);
  React.useEffect(() => element && bind ? bind(element, () => latest.current, position, () => latestAction.current) : undefined, [bind, element, position]);
  return setElement;
}
export type ChatItemMenuHandlers = Pick<React.HTMLAttributes<HTMLElement>,
  "tabIndex" | "aria-haspopup" | "aria-label" | "onContextMenu" | "onKeyDown">;
const pendingMenu = new WeakMap<Document, AbortController>();

export function copyItemAction(text: string, tooltip = t("chat.itemMenu.copyHint")): ChatItemMenuAction {
  return { id: "copyItem", label: t("chat.itemMenu.copy"), tooltip, enabled: text.length > 0,
    run: () => copyTextToClipboard(text) };
}

export function quickForkItemActions(run?: (quickDestination: QuickForkDestination) => void, pending = false): ChatItemMenuAction[] {
  const unavailable = pending ? "chat.itemMenu.forkPendingHint" : "chat.itemMenu.forkUnavailableHint";
  return [
    { id: "forkItemChildThread", label: t("chat.itemMenu.forkChildThread"), enabled: Boolean(run),
      tooltip: t(run ? "chat.itemMenu.forkChildThreadHint" : unavailable), run: () => run?.("child_thread") },
    { id: "forkItemChildSession", label: t("chat.itemMenu.forkChildSession"), enabled: Boolean(run),
      tooltip: t(run ? "chat.itemMenu.forkChildSessionHint" : unavailable), run: () => run?.("child_session") },
  ];
}

export function forkItemActions(run?: (quickDestination?: QuickForkDestination) => void, pending = false): ChatItemMenuAction[] {
  const unavailable = pending ? "chat.itemMenu.forkPendingHint" : "chat.itemMenu.forkUnavailableHint";
  return [...quickForkItemActions(run, pending),
    { id: "forkItem", label: t("chat.itemMenu.customFork"), enabled: Boolean(run),
      tooltip: t(run ? "chat.itemMenu.customForkHint" : unavailable), run: () => run?.() },
  ];
}

/** 在现有根节点接线；动作及选区只在打开菜单时读取，不为每项挂载浮层。 */
export function useChatItemMenu(
  getActions: () => ChatItemMenuAction[] | Promise<ChatItemMenuAction[]>, enabled = true, getTarget?: () => ChatItemTarget | undefined,
  onVisibilityChange?: ChatItemMenuRequest["onVisibilityChange"],
): ChatItemMenuHandlers {
  const showMenu = React.useContext(ChatItemMenuContext);
  const owner = React.useContext(ChatItemOwnerContext);
  const open = (event: React.MouseEvent<HTMLElement> | React.KeyboardEvent<HTMLElement>, keyboard: boolean) => {
    if (!showMenu || !enabled || event.defaultPrevented) return;
    const target = event.target as HTMLElement;
    const source = event.currentTarget;
    // 链接与图片的专属菜单优先于外层消息；输入框及嵌入编辑器保留自己的菜单。
    if (target.closest('input, textarea, [contenteditable="true"], .monaco-editor')) return;
    const link = target.closest('a[href]');
    if (link && link !== source && !(source === target && target.tagName === "IMG")) return;
    const available = getActions();
    const selection = source.ownerDocument.getSelection();
    const root = source.getRootNode();
    // 普通选区端点会被重定位到 ShadowRoot 宿主，使用组合范围取得真实端点。
    const range = selection?.getComposedRanges({ shadowRoots: "host" in root ? [root as ShadowRoot] : [] })[0];
    const selectedText = selection && range
      && source.contains(range.startContainer) && source.contains(range.endContainer)
      ? selection.toString() : "";
    const copySelection: ChatItemMenuAction[] = selectedText ? [{
      id: "copySelection", label: t("chat.itemMenu.copySelection"), tooltip: t("chat.itemMenu.copySelectionHint"),
      run: () => copyTextToClipboard(selectedText),
    }] : [];
    if (Array.isArray(available) && available.length === 0 && copySelection.length === 0) return;
    event.preventDefault();
    event.stopPropagation();
    const pointer = event as React.MouseEvent<HTMLElement>;
    const targetItem = getTarget?.();
    const document = source.ownerDocument;
    const anchor = keyboard ? source : { x: pointer.clientX, y: pointer.clientY };
    pendingMenu.get(document)?.abort();
    const show = (actions: ChatItemMenuAction[]) => {
      if (source.isConnected && actions.length + copySelection.length > 0) showMenu({
        source, target: targetItem && owner ? { ...targetItem, ...owner } : undefined,
        anchor, actions: [...copySelection, ...actions], onVisibilityChange,
      });
    };
    if (Array.isArray(available)) { show(available); return; }
    const pending = new AbortController();
    pendingMenu.set(document, pending);
    const cancel = () => pending.abort();
    document.addEventListener("pointerdown", cancel, { capture: true, signal: pending.signal });
    document.addEventListener("keydown", cancel, { capture: true, signal: pending.signal });
    void available.then(actions => {
      if (!pending.signal.aborted) show(actions);
    }).catch(error => {
      if (!pending.signal.aborted) show([{
        id: "unavailable", label: t("chat.itemMenu.referenceUnavailable"), tooltip: String(error), enabled: false, run() {},
      }]);
    }).finally(cancel);
  };
  return !showMenu || !enabled ? {} : {
    tabIndex: 0,
    "aria-haspopup": "menu",
    onContextMenu: event => open(event, false),
    onKeyDown: event => {
      if (event.key === "ContextMenu" || event.key === "F10" && event.shiftKey) open(event, true);
    },
  };
}

export type ForkItem = (selection: string | readonly string[], quickDestination?: QuickForkDestination,
  point?: NonNullable<TimelineItem["responseSources"]>[number]["source"]["fork_point"]) => void;

export function responseItemMenuActions(item: TimelineItem, onForkItem?: ForkItem, part?: ToolItemPart): ChatItemMenuAction[] {
  if (item.kind !== "aggregated_text" && item.kind !== "aggregated_tool") return [];
  const actions: ChatItemMenuAction[] = [];
  if (item.kind === "aggregated_text") {
    actions.push(copyItemAction(item.text));
  } else if (part) {
    actions.push(copyItemAction(part === "tool_call" ? item.inputText : item.resultText));
  } else {
    const text = [item.toolName,
      item.inputText ? t("chat.tool.inputBody", item.inputText) : "",
      item.resultText ? t("chat.tool.outputBody", item.resultText) : "",
    ].filter(Boolean).join("\n\n");
    actions.push(copyItemAction(text, t(item.detailsLoaded ? "chat.itemMenu.copyToolHint" : "chat.itemMenu.copyToolSummaryHint")));
    if (item.inputText) actions.push({ id: "copyArguments", label: t("chat.itemMenu.copyArguments"),
      tooltip: t("chat.itemMenu.copyArgumentsHint"), run: () => copyTextToClipboard(item.inputText) });
    if (item.resultText) actions.push({ id: "copyResult", label: t("chat.itemMenu.copyResult"),
      tooltip: t("chat.itemMenu.copyResultHint"), run: () => copyTextToClipboard(item.resultText) });
  }
  return [...actions, ...responseItemForkActions(item, onForkItem, part)];
}

export function responseItemForkActions(item: Extract<TimelineItem, { kind: "aggregated_text" | "aggregated_tool" }>,
  onForkItem?: ForkItem, part?: ToolItemPart): ChatItemMenuAction[] {
  const lastSource = part ? item.responseSources?.find(source => source.kind === part) : item.responseSources?.at(-1);
  const anchor = lastSource?.source.item_id;
  const point = lastSource?.source.fork_point;
  const pending = item.kind === "aggregated_tool" ? !point && lastSource?.status !== "completed" : item.active;
  return forkItemActions(anchor && onForkItem && !pending
    ? quickDestination => onForkItem(anchor, quickDestination, point) : undefined, pending);
}
