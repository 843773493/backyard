import { describe, expect, test } from "bun:test";
import {
  FOLDER_ID,
  SESSION_ID,
  TARGET_FOLDER_ID,
  clickMenuButton,
  getClipboardText,
  installClipboard,
  renderFolderMenu,
  setClipboardText,
} from "./sessionFolderClipboardHarness";

const workspaceId = JSON.stringify(["gw_origin", "ws", "connection"]);
const root = "backyard://gw_origin/workspace/ws/resources";

describe("会话分组「复制 URI → 移至剪贴板指定的分组」真实链路", () => {
  test("复制分组 URI 后，移动只提交同工作区分组 ID", async () => {
    installClipboard();
    const source = await renderFolderMenu({
      workspaceId,
      folderId: FOLDER_ID,
      parentNodeId: null,
      name: "源文件夹",
    });
    await clickMenuButton(source.tree, "复制 URI");
    expect(getClipboardText()).toBe(`${root}/folder/${FOLDER_ID}`);

    const target = await renderFolderMenu({
      workspaceId,
      folderId: TARGET_FOLDER_ID,
      parentNodeId: null,
      name: "目标文件夹",
    });
    await clickMenuButton(target.tree, "移至剪贴板指定的分组");

    expect(target.errors).toEqual([]);
    expect(target.moveSessionFolderCalls).toEqual([
      [workspaceId, TARGET_FOLDER_ID, FOLDER_ID, null],
    ]);
    expect(target.statuses).toEqual(["分组 目标文件夹 的移动变更已保存本地，等待提交"]);
  });

  test.each([FOLDER_ID, `${root}/session/${SESSION_ID}`, `backyard://other/workspace/ws/resources/folder/${FOLDER_ID}`])(
    "拒绝用作分组地址 %s", async text => {
      installClipboard();
      setClipboardText(text);
      const target = await renderFolderMenu({
        workspaceId, folderId: TARGET_FOLDER_ID, parentNodeId: null, name: "目标文件夹",
      });
      await clickMenuButton(target.tree, "移至剪贴板指定的分组");
      expect(target.moveSessionFolderCalls).toEqual([]);
      expect(target.errors).toHaveLength(1);
    },
  );
});
