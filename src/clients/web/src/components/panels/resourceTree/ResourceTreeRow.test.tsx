import { expect, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { ChatItemMenuContext, type ChatItemMenuAction } from "../../chat/itemContextMenu";
import { workspaceResourceDisplay } from "../../../state/display/workspaceResourceDisplay";
import ResourceTreeRow from "./ResourceTreeRow";

test("浏览器标签行只交付该页 URI，点击和复制不冒泡到实例", () => {
  const browserId = "browser_" + "1".repeat(32);
  const pageId = "page_" + "2".repeat(32);
  const opened: Array<[string, string | undefined]> = [];
  const copied: string[] = [];
  let actions: readonly ChatItemMenuAction[] = [];
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<ChatItemMenuContext.Provider value={menu => { actions = menu.actions; }}>
    <ResourceTreeRow previewContext="thread" selected={false} busy={false} workspace={JSON.stringify(["gw", "ws"])}
      resource={workspaceResourceDisplay({ resource_id: browserId, workspace_id: "ws", kind: "browser",
        retention_scope: "workspace", source_thread: null, owner_revision: 3, status: "running",
        reconciliation_status: "verified", available_actions: ["stop", "delete"],
        metadata: { title: "浏览器", pages: [{page_id: pageId, title: "标签"}, {page_id: "invalid"}] },
        created_at: "2026-10-30T00:00:00Z", updated_at: "2026-10-30T00:00:00Z" })}
      onControl={() => { throw new Error("不能调用实例操作"); }} onCopy={uri => copied.push(uri)}
      onOpenTerminal={() => {}} onOpenBrowser={(id, page) => opened.push([id, page])} />
  </ChatItemMenuContext.Provider>); });
  try {
    const buttons = () => renderer.root.findAllByType("button");
    act(() => buttons().find(button => button.props.className === "resource-tree-chevron")!.props.onClick());
    const tab = renderer.root.findByProps({className: "resource-tree-row resource-tree-tab"});
    const [open, copy, menu] = tab.findAllByType("button");
    act(() => copy!.props.onClick());
    expect(copied).toEqual([`backyard://gw/workspace/ws/resources/browser/${browserId}/tabs/${pageId}`]);
    expect(opened).toEqual([]);
    act(() => menu!.props.onClick({ currentTarget: {} }));
    expect(actions.map(action => action.id)).toEqual(["open", "copyUri"]);
    act(() => open!.props.onClick());
    expect(opened).toEqual([[browserId, pageId]]);
  } finally { act(() => renderer.unmount()); }
});
