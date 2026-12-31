import { describe, expect, test } from "bun:test";
import React from "react";
import { act, create } from "react-test-renderer";
import type { ToolCatalogItem } from "../../types/toolTesting";
import AgentToolTree, { type ToolGroup } from "./AgentToolTree";

function tool(
  toolId: string,
  executionEnabled: boolean,
  modelVisible: boolean,
): ToolCatalogItem {
  return {
    tool_id: toolId,
    name: toolId,
    origin: "builtin",
    description: `${toolId} description`,
    parameters: {},
    category: "general",
    group_id: "default",
    group_name: "默认工具",
    kind: "default",
    execution_enabled: executionEnabled,
    model_visible: modelVisible,
    test_supported: true,
    execution_locked: false,
    model_visibility_locked: false,
  };
}

function renderTree(
  group: ToolGroup,
  callbacks: {
    onToggleGroupCapability: (group: ToolGroup, capability: "execution" | "model") => void;
    onToggleToolExecution: (toolId: string) => void;
    onToggleToolModelVisibility: (toolId: string) => void;
  },
) {
  return create(
    <AgentToolTree
      groups={[group]}
      loading={false}
      savingToolIds={new Set()}
      runs={new Map()}
      testingTools={new Set()}
      collapsedGroups={new Set()}
      onToggleCollapsed={() => {}}
      onToggleGroupCapability={callbacks.onToggleGroupCapability}
      onToggleToolExecution={callbacks.onToggleToolExecution}
      onToggleToolModelVisibility={callbacks.onToggleToolModelVisibility}
      onRunTest={() => {}}
    />,
  );
}

describe("AgentToolTree 工具能力按钮", () => {
  test("使用工具和眼睛两个图标按钮，不再渲染复选框", () => {
    const renderer = renderTree(
      {
        id: "default",
        name: "默认工具",
        kind: "default",
        items: [tool("read_file", true, true)],
      },
      {
        onToggleGroupCapability: () => {},
        onToggleToolExecution: () => {},
        onToggleToolModelVisibility: () => {},
      },
    );

    expect(renderer.root.findAllByType("input")).toHaveLength(0);
    const buttons = renderer.root.findAllByType("button");
    expect(buttons.map((button) => button.props["aria-label"])).toEqual([
      "折叠 默认工具",
      "默认工具：关闭工具能力",
      "默认工具：隐藏工具说明",
      "read_file：关闭工具能力",
      "read_file：隐藏工具说明",
      undefined,
    ]);
    expect(buttons[5].props.title).toBe("测试 read_file");
    expect(buttons[1].findByType("span").props.className).toContain("codicon-tools");
    expect(buttons[2].findAllByType("span").map((span) => span.props.className)).toContain("codicon codicon-eye");
    renderer.unmount();
  });

  test("只在改变 Provider 工具定义的眼睛按钮上展示缓存警告", () => {
    const renderer = renderTree({
      id: "mixed",
      name: "混合工具",
      kind: "extension",
      items: [
        { ...tool("apply_patch", true, true), visibility_changes_prefix: true },
        tool("search_tools", true, true),
        { ...tool("mcp__mini__echo", true, false), origin: "mcp" },
        { ...tool("custom_ci", true, true), origin: "custom" },
      ],
    }, {
      onToggleGroupCapability: () => {},
      onToggleToolExecution: () => {},
      onToggleToolModelVisibility: () => {},
    });
    const buttons = renderer.root.findAllByType("button");
    const eyes = buttons.filter((button) => button.findAllByType("span").some((span) => span.props.className === "codicon codicon-eye"));
    const warnings = eyes.filter((button) => button.findAllByType("span").some((span) => span.props.className?.includes("composer-tool-cache-warning")));
    // 此时组级点击只会打开隐藏的 MCP 定义，不会改变已开启的内置工具。
    expect(warnings.map((button) => button.props["aria-label"])).toEqual(["apply_patch：隐藏工具说明"]);
    act(() => warnings[0].props.onFocus({ currentTarget: { matches: () => true } }));
    expect(renderer.root.findByProps({ role: "tooltip" }).props.children).toContain("下次请求可能无法复用已有的上下文缓存");
    renderer.unmount();
  });

  test("执行能力关闭时模型可见按钮被禁用，并支持点击回调", () => {
    const calls: string[] = [];
    const group: ToolGroup = {
      id: "extension:test",
      name: "扩展工具",
      kind: "extension",
      items: [tool("custom_tool", false, false)],
    };
    const renderer = renderTree(group, {
      onToggleGroupCapability: (_group, capability) => calls.push(`group:${capability}`),
      onToggleToolExecution: (toolId) => calls.push(`execution:${toolId}`),
      onToggleToolModelVisibility: (toolId) => calls.push(`model:${toolId}`),
    });

    const buttons = renderer.root.findAllByType("button");
    expect(buttons[2].props.disabled).toBe(true);
    act(() => buttons[1].props.onClick());
    act(() => buttons[3].props.onClick());
    expect(calls).toEqual(["group:execution", "execution:custom_tool"]);
    renderer.unmount();
  });

  test("组级混合状态通过 aria-pressed=mixed 暴露给辅助技术", () => {
    const renderer = renderTree(
      {
        id: "default",
        name: "默认工具",
        kind: "default",
        items: [tool("read_file", true, true), tool("write_file", false, false)],
      },
      {
        onToggleGroupCapability: () => {},
        onToggleToolExecution: () => {},
        onToggleToolModelVisibility: () => {},
      },
    );

    const buttons = renderer.root.findAllByType("button");
    expect(buttons[1].props["aria-pressed"]).toBe("mixed");
    renderer.unmount();
  });

  test("执行关闭项仍参与模型可见性聚合，避免组状态虚假显示为开启", () => {
    const renderer = renderTree(
      {
        id: "extension:test",
        name: "扩展工具",
        kind: "extension",
        items: [tool("visible", true, true), tool("disabled", false, false)],
      },
      {
        onToggleGroupCapability: () => {},
        onToggleToolExecution: () => {},
        onToggleToolModelVisibility: () => {},
      },
    );

    const buttons = renderer.root.findAllByType("button");
    expect(buttons[2].props["aria-pressed"]).toBe("mixed");
    expect(buttons[2].props["aria-label"]).toBe("扩展工具：隐藏工具说明");
    expect(buttons[2].props.disabled).toBe(false);
    renderer.unmount();
  });
});
