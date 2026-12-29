import { afterEach, describe, expect, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import AgentSessionsContextMenus from "./AgentSessionsContextMenus";
import WarmConfirmProvider from "../shell/WarmConfirmProvider";
import {
  PARENT_SESSION_ID,
  SESSION_ID,
  TARGET_FOLDER_ID,
  clickMenuButton,
  getClipboardText,
  installClipboard,
  renderFolderMenu,
  setClipboardText,
} from "./sessionFolderClipboardHarness";

const errorTrees: ReactTestRenderer[] = [];
afterEach(async () => {
  await act(async () => { for (const tree of errorTrees.splice(0)) tree.unmount(); });
});

const workspaceId = JSON.stringify(["gw_origin", "ws", "connection"]);
const uri = "backyard://gw_origin/workspace/ws/resources/session/";

describe("会话「复制 URI → 粘贴移动」真实链路", () => {
  test("粘贴会话 URI 时只把同工作区会话交给 assignSessionFolder", async () => {
    installClipboard();
    setClipboardText(uri + SESSION_ID);

    const target = await renderFolderMenu({
      workspaceId,
      folderId: TARGET_FOLDER_ID,
      parentNodeId: null,
      name: "目标文件夹",
    });
    await clickMenuButton(target.tree, "将剪贴板会话移动到此处");

    expect(target.errors).toEqual([]);
    expect(target.assignSessionFolderCalls).toEqual([
      [workspaceId, SESSION_ID, TARGET_FOLDER_ID],
    ]);
    expect(target.statuses).toEqual([
      "会话 " + SESSION_ID + " 移入 目标文件夹 的变更已保存本地，等待提交",
    ]);
  });

  test("右键保留复制会话 URI，绑定改用拖放或剪切粘贴", async () => {
    installClipboard();
    const statuses: string[] = [];
    let tree!: ReactTestRenderer;
    await act(async () => {
      tree = create(
        <WarmConfirmProvider>
          <AgentSessionsContextMenus
            sessionMenu={{
              sessionId: PARENT_SESSION_ID,
              workspaceId,
              title: "父会话",
              parentSessionId: null,
              x: 10,
              y: 10,
            }}
            workspaceMenu={null}
            onCloseSessionMenu={() => undefined}
            onCloseWorkspaceMenu={() => undefined}
            onRenameSession={() => undefined}
            onDeleteSession={() => undefined}
            onUnbindSession={() => undefined}
            onForkSessionContext={async () => undefined}
            canCreateChildSession
            onCreateCatalogSession={() => undefined}
            onRequestCreateSessionFolder={() => undefined}
            onCopySessionInformation={async () => undefined}
            onRenameWorkspace={() => undefined}
            onOpenWorkspaceDetails={async () => undefined}
            onCopyWorkspaceInformation={async () => undefined}
            onRemoveWorkspace={() => undefined}
            onManageBackend={async () => undefined}
            onStatusChange={(message) => statuses.push(message)}
            onError={(message) => { throw new Error(`成功操作不应触发错误：${message}`); }}
          />
        </WarmConfirmProvider>,
      );
      await new Promise<void>((resolve) => setTimeout(resolve, 0));
    });

    errorTrees.push(tree);
    expect(JSON.stringify(tree.toJSON())).not.toContain("绑定为子会话");
    await clickMenuButton(tree, "复制 URI");
    expect(getClipboardText()).toBe(uri + PARENT_SESSION_ID);
  });

  test.each(["backyard://other/workspace/ws", "backyard://gw_origin/workspace/other"])("拒绝跨归属移动 %s", async root => {
    installClipboard();
    setClipboardText(root + "/resources/session/" + SESSION_ID);
    const target = await renderFolderMenu({ workspaceId, folderId: TARGET_FOLDER_ID, parentNodeId: null, name: "目标" });
    errorTrees.push(target.tree);
    await clickMenuButton(target.tree, "将剪贴板会话移动到此处");
    expect(target.assignSessionFolderCalls).toEqual([]);
    expect(target.errors[0]).toContain("同一 Gateway");
  });

  test.each([
    ["复制 URI", "session", "ready"],
    ["复制 URI", "workspace", "offline"],
    ["复制会话信息", "session", "ready"],
    ["从上下文创建分支", "session", "ready"],
    ["复制工作区信息", "workspace", "ready"],
    ["管理后端", "workspace", "offline"],
  ] as const)("%s 失败交给显式错误出口并保留发起身份", async (label, kind, status) => {
    installClipboard();
    setClipboardText(uri + SESSION_ID);
    const reject = async () => { throw new Error("fixture-operation-rejected"); };
    Object.defineProperty(navigator.clipboard, "writeText", { value: reject });
    const errors: string[] = [];
    const statuses: string[] = [];
    let tree!: ReactTestRenderer;
    await act(async () => {
      tree = create(<WarmConfirmProvider><AgentSessionsContextMenus
        sessionMenu={kind === "session" ? { sessionId: PARENT_SESSION_ID, workspaceId, title: "发起会话", parentSessionId: null, x: 10, y: 10 } : null}
        workspaceMenu={kind === "workspace" ? { workspaceId, name: "发起工作区",
          removable: true, canManageBackend: true, status, x: 10, y: 10 } : null}
        onCloseSessionMenu={() => undefined} onCloseWorkspaceMenu={() => undefined}
        onRenameSession={() => undefined} onDeleteSession={() => undefined} onUnbindSession={() => undefined}
        onForkSessionContext={reject} canCreateChildSession onCreateCatalogSession={() => undefined}
        onRequestCreateSessionFolder={() => undefined} onCopySessionInformation={reject}
        onRenameWorkspace={() => undefined} onOpenWorkspaceDetails={async () => undefined} onCopyWorkspaceInformation={reject} onRemoveWorkspace={() => undefined}
        onManageBackend={reject}
        onStatusChange={message => statuses.push(message)} onError={message => errors.push(message)}
      /></WarmConfirmProvider>);
      errorTrees.push(tree);
      await new Promise<void>(resolve => setTimeout(resolve, 0));
    });
    await clickMenuButton(tree, label);
    expect(errors).toHaveLength(1);
    expect(errors[0]).toContain("fixture-operation-rejected");
    expect(errors[0]).toContain("gw_origin");
    if (kind === "session") expect(errors[0]).toContain(PARENT_SESSION_ID);
    expect(statuses.every(message => !message.includes("fixture-operation-rejected"))).toBe(true);
  });
});
