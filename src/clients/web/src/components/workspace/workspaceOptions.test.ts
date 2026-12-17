import { expect, test } from "bun:test";
import { workspaceLabels } from "./workspaceOptions";

test("同名工作区的菜单和选中标题可区分，尾号冲突时保留完整 ID", () => {
  const items = ["a12345678", "b12345678", "c87654321"].map(workspace_id => ({ name: "项目", workspace_id }));
  items.push({ name: "默认", workspace_id: "d12345678" });
  expect(items.map(workspaceLabels(items))).toEqual(["项目 · a12345678", "项目 · b12345678", "项目 · 87654321", "默认"]);
});
