import { afterEach } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import SessionResourceOverlays from "./SessionResourceOverlays";
import type { SessionResourceExplorerController } from "../../hooks/session/useSessionResourceExplorer";

/**
 * 「复制 → 粘贴移动」真实链路的共享装配：驱动 SessionResourceOverlays 与
 * AgentSessionsContextMenus 的真实菜单按钮，经 navigator.clipboard 桩与假
 * explorer 观察提交结果。只服务 agentSessions 下两个链路测试文件。
 *
 * 剪贴板桩走真实 utils/clipboard 的 Clipboard API 路径（不 mock 模块函数），
 * 避免跨文件的模块级 mock 泄漏影响同批次其它剪贴板测试。
 */

// 后端 canonical：folder 与 session 同表、id 一律 ses_ + 32 位小写 hex +
// UUIDv7 位 profile（app/core/session_catalog_store.py:validate_session_id）。
export const FOLDER_ID = "ses_0190f2a3b4c5700080000000000000ab";
export const TARGET_FOLDER_ID = "ses_0190f2a3b4c5700080000000000000cd";
export const SESSION_ID = "ses_0190f2a3b4c570008000000000000001";
export const PARENT_SESSION_ID = "ses_0190f2a3b4c570008000000000000002";

let clipboardText = "";
let previousNavigatorDescriptor: PropertyDescriptor | undefined;

afterEach(() => {
  clipboardText = "";
  if (previousNavigatorDescriptor) {
    Object.defineProperty(globalThis, "navigator", previousNavigatorDescriptor);
  } else {
    Reflect.deleteProperty(globalThis, "navigator");
  }
  previousNavigatorDescriptor = undefined;
});

/** 当前剪贴板内容；链路测试用它模拟「先复制、后粘贴」。 */
export function setClipboardText(text: string): void {
  clipboardText = text;
}

/** 读取剪贴板桩里的内容。 */
export function getClipboardText(): string {
  return clipboardText;
}

/**
 * 安装 navigator.clipboard 桩：复制写入、读取返回，模拟真实的「复制 → 粘贴」。
 * utils/clipboard 的 Clipboard API 分支会直接命中该桩；用 restore 还原 navigator。
 */
export function installClipboard(): void {
  previousNavigatorDescriptor = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: {
      clipboard: {
        writeText: async (text: string) => {
          clipboardText = text;
        },
        readText: async () => clipboardText,
      },
    },
  });
}

/** 假 explorer：只记录本链路真正触发的动作，其余动作无副作用。 */
export function fakeExplorer(): {
  explorer: SessionResourceExplorerController;
  moveSessionFolderCalls: unknown[][];
  assignSessionFolderCalls: unknown[][];
} {
  const moveSessionFolderCalls: unknown[][] = [];
  const assignSessionFolderCalls: unknown[][] = [];
  const explorer = {
    expandedIds: new Set<string>(),
    toggleExpanded: () => undefined,
    placeWorkspaceNode: async () => undefined,
    loadBranch: async () => undefined,
    moveSessionFolder: async (...args: unknown[]) => {
      moveSessionFolderCalls.push(args);
    },
    assignSessionFolder: async (...args: unknown[]) => {
      assignSessionFolderCalls.push(args);
    },
  } as unknown as SessionResourceExplorerController;
  return { explorer, moveSessionFolderCalls, assignSessionFolderCalls };
}

/** 按可见菜单标签定位并点击真实 button，走组件自己的 onClick 链路。 */
export function clickMenuButton(
  tree: ReactTestRenderer,
  label: string,
): Promise<void> {
  const buttons = tree.root.findAll(
    (node) =>
      node.type === "button"
      && node.findAll((child) => child.props?.children === label).length > 0,
  );
  const button = buttons[0];
  if (!button) throw new Error("未找到菜单按钮: " + label);
  return act(async () => {
    button.props.onClick();
    await new Promise<void>((resolve) => setTimeout(resolve, 0));
  });
}

export interface OverlaysHarness {
  tree: ReactTestRenderer;
  moveSessionFolderCalls: unknown[][];
  assignSessionFolderCalls: unknown[][];
  statuses: string[];
  errors: string[];
}

/** 渲染 SessionResourceOverlays 的文件夹右键菜单并收集链路观测值。 */
export async function renderFolderMenu(folderMenu: {
  workspaceId: string;
  folderId: string;
  parentNodeId: string | null;
  name: string;
}): Promise<OverlaysHarness> {
  const { explorer, moveSessionFolderCalls, assignSessionFolderCalls } = fakeExplorer();
  const statuses: string[] = [];
  const errors: string[] = [];
  let tree!: ReactTestRenderer;
  await act(async () => {
    tree = create(
      <SessionResourceOverlays
        onRequestAddWorkspace={() => undefined}
        workspaceFolderMenu={null}
        setWorkspaceFolderMenu={() => undefined}
        setWorkspaceFolderEditor={() => undefined}
        folderMenu={{ ...folderMenu, nodeId: folderMenu.folderId, x: 10, y: 10 }}
        setFolderMenu={() => undefined}
        resourceDialog={null}
        setResourceDialog={() => undefined}
        explorer={explorer}
        canCreateInSessionFolder
        onCreateCatalogSession={() => undefined}
        onSessionFolderDeleted={async () => undefined}
        onStatusChange={(message) => statuses.push(message)}
        onClearError={() => undefined}
        handleError={(prefix, error) => {
          errors.push(prefix + ": " + String((error as Error)?.message ?? error));
        }}
      />,
    );
    await new Promise<void>((resolve) => setTimeout(resolve, 0));
  });
  return { tree, moveSessionFolderCalls, assignSessionFolderCalls, statuses, errors };
}
