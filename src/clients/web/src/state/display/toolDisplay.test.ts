import { expect, spyOn, test } from "bun:test";

import type { TimelineItem } from "../timeline/timelineTypes";
import {
  deriveToolRowDisplay,
  isRoutineInternalToolItem,
  isSkillInternalToolItem,
} from "./toolDisplay";

type AggregatedToolItem = Extract<TimelineItem, { kind: "aggregated_tool" }>;

function toolItem(toolName: string): AggregatedToolItem {
  return {
    kind: "aggregated_tool",
    id: `tool_${toolName}`,
    toolName,
    inputText: "",
    resultText: "",
    timestamp: null,
    rawStart: {
      args: {
        cmd: "pwd",
        workdir: "/workspace",
        yield_time_ms: 10000,
      },
    },
    rawEnd: {
      result: {
        chunk_id: "08f1b4",
        terminal_id: "term_exec_command",
        exit_code: 0,
        output: "/workspace",
        original_token_count: 2,
      },
    },
    active: false,
  };
}

function newProtocolToolItem(
  toolName: string,
  input: Record<string, unknown>,
  result: Record<string, unknown>,
): AggregatedToolItem {
  return {
    ...toolItem(toolName),
    inputText: JSON.stringify(input),
    resultText: JSON.stringify(result),
    rawStart: {},
    rawEnd: {},
  };
}

test("统一结果保留终端命令输出与资源身份，不嵌套解包业务字段", () => {
  const item = newProtocolToolItem("exec_command", { cmd: "pwd" }, {
    status: "success", result: { terminal_id: "term_wire", exit_code: 0, output: "/workspace", status: "success", result: "data" },
  });
  const display = deriveToolRowDisplay(item, true);
  expect(display.previewText).toBe("命令已结束");
  expect(display.detailsContent?.result).toContain("term_wire");
  expect(display.detailsContent?.result).toContain("/workspace");
});

test("单次命令结束后区分终端 ID 与输出块 ID，不承诺可以重开终端", () => {
  const item = toolItem("exec_command");
  const display = deriveToolRowDisplay(item, true);

  expect(display.previewText).toBe("命令已结束");
  expect(display.detailsContent?.result).toContain("终端 ID：`term_exec_command`");
  expect(display.detailsContent?.result).toContain("输出块 ID：08f1b4");
  expect(display.detailsContent?.result).not.toContain("重新打开终端");
  expect(display.detailsContent?.result).toContain("/workspace");
  expect(display.detailsContent?.input).toContain("10000");
});

test("exec_command 优先使用新协议的参数和结果字段，并识别 exit_code 为 0", () => {
  const item = newProtocolToolItem(
    "exec_command",
    { cmd: "ls -la", workdir: ".", yield_time_ms: 10000 },
    {
      chunk_id: "b13a0c",
      output: "README.md",
      exit_code: 0,
      status: "success",
    },
  );
  const display = deriveToolRowDisplay(item, true);

  expect(display.previewText).toBe("命令已结束");
  expect(display.detailsContent?.input).toContain("ls -la");
  expect(display.detailsContent?.result).toContain("README.md");
  expect(display.detailsContent?.result).toContain("命令已结束");
  expect(display.detailsContent?.result).not.toContain("终端 ID");
});

test("展开终端工具行时预览和详情共用一次参数与结果解析", () => {
  const item = newProtocolToolItem(
    "exec_command",
    { cmd: "bun run dev", workdir: "/workspace" },
    { output: "x".repeat(100_000), exit_code: 0 },
  );
  const observation = (() => {
    const parse = spyOn(JSON, "parse");
    try {
      return {
        display: deriveToolRowDisplay(item, true),
        parsedPayloads: parse.mock.calls.map(([payload]) => payload),
      };
    } finally {
      parse.mockRestore();
    }
  })();

  expect(observation.parsedPayloads).toHaveLength(2);
  expect(observation.parsedPayloads.filter((payload) => payload === item.inputText)).toHaveLength(1);
  expect(observation.parsedPayloads.filter((payload) => payload === item.resultText)).toHaveLength(1);
  expect(observation.display.previewText).toBe("命令已结束");
  expect(observation.display.detailsContent?.input).toContain("bun run dev");
  expect(observation.display.detailsContent?.result).toContain("x".repeat(100_000));
});

test("后台 exec_command 只返回 session_id 时显示仍在运行", () => {
  const item = newProtocolToolItem(
    "exec_command",
    { cmd: "bun run dev", yield_time_ms: 1000 },
    {
      session_id: "term_background",
      output: "服务已启动",
    },
  );
  const display = deriveToolRowDisplay(item, true);

  expect(display.previewText).toBe("命令运行中");
  expect(display.detailsContent?.result).toContain("命令运行中");
  expect(display.detailsContent?.result).toContain("term_background");
});

test("终端失败显示退出码或拒绝原因，并保留结果详情", () => {
  const command = {
    ...newProtocolToolItem("exec_command", { cmd: "ls" }, { exit_code: 2, output: "文件不存在" }),
    failed: true,
  };
  const rejected = {
    ...newProtocolToolItem("write_stdin", { session_id: "closed" }, {}),
    failed: true,
    resultText: "终端插件不可用，命令尚未提交",
  };
  const completedCommand = deriveToolRowDisplay(command, true);
  expect(completedCommand.previewText).toBe("退出码 2");
  expect(completedCommand.detailsContent?.result).toContain("命令失败");
  expect(completedCommand.detailsContent?.result).toContain("文件不存在");
  const rejectedCommand = deriveToolRowDisplay(rejected, true);
  expect(rejectedCommand.previewText).toBe(rejected.resultText);
  expect(rejectedCommand.detailsContent?.result).toContain(rejected.resultText);
  expect(deriveToolRowDisplay({ ...rejected, outcomeUnknown: true }, false).previewText).toBe("未确认返回结果");
});

test("结构化工具失败优先显示错误原因", () => {
  for (const error of ["页面已关闭", { code: "closed", message: "页面已关闭" }]) {
    const item = newProtocolToolItem("invoke_extension_tool", {}, { status: "error", error, stdout: "先前输出" });
    item.failed = true;
    expect(deriveToolRowDisplay(item, false).previewText).toBe("invoke_extension_tool 返回：页面已关闭");
  }
});

test("直接投影的调试配置调用失败时不把旧状态快照当成本次结果", () => {
  const item = newProtocolToolItem("list_debug_configurations", {}, {
    ok: false,
    error: { code: "debug_not_available", message: "调试服务不可用" },
    state: { status: "exited", active_configuration_name: "demo", configurations: [{ name: "demo" }] },
  });
  item.failed = true;
  expect(deriveToolRowDisplay(item, true)).toMatchObject({
    toolLabel: "查看调试配置", previewText: "调试服务不可用",
    detailsContent: { rawResult: true, result: item.resultText },
  });
});

test("已移除的 filesystem execute 不再属于常规内部工具", () => {
  expect(isRoutineInternalToolItem(toolItem("execute"))).toBe(false);
});

test("write_stdin 的调用参数与回执引用同一终端时只展示一次终端 ID", () => {
  const item = toolItem("write_stdin");
  item.rawStart.args = {
    session_id: "term_running",
    chars: "yes\r",
  };
  item.rawEnd.result = {
    chunk_id: "8f3e9d",
    terminal_id: "term_running",
    session_id: "term_running",
    output: "yes",
    wall_time_seconds: 0.25,
  };
  const display = deriveToolRowDisplay(item, true);

  expect(display.previewText).toBe("命令运行中");
  expect(display.detailsContent?.input).not.toContain("term_running");
  expect(display.detailsContent?.result).toContain("终端 ID：`term_running`");
  expect(display.detailsContent?.result).toContain("yes");
  const interactive = newProtocolToolItem("write_stdin", { session_id: "term_running", chars: "" }, {
    terminal_id: "term_running", session_id: "term_running", status: "interactive",
  });
  expect(deriveToolRowDisplay(interactive, false).previewText).toBe("交互终端仍在运行");
});

test("未知工具结果不使用会误导为成功的折叠文案", () => {
  const item = toolItem("read_file");
  item.outcomeUnknown = true;

  expect(deriveToolRowDisplay(item, false).previewText).toBe("未确认返回结果");
});

test("普通文件读取不按路径推断 Skill 来源或宣称已加载", () => {
  const item = toolItem("read_file");
  item.rawStart.args = {
    path: ".bkyd/skills/guide.md",
  };

  expect(isSkillInternalToolItem(item)).toBe(false);
  expect(deriveToolRowDisplay(item, false).previewText).toBe("read_file 处理：.bkyd/skills/guide.md");
});

test("Skill 加载工具由明确工具名分类，错误回执保留原结果", () => {
  const item = toolItem("skill_load");
  item.resultText = '{"status":"error","name":"browser-control"}';
  item.rawEnd.result = item.resultText;
  expect(isSkillInternalToolItem(item)).toBe(true);
  expect(deriveToolRowDisplay(item, false).previewText).toContain('"status":"error"');
});

test("悬停参数来自完整调用输入并保留 JSON 结构", () => {
  const item = newProtocolToolItem(
    "invoke_extension_tool",
    { tool_name: "read_context", arguments: { uri: "backyard://workspace/ws" } },
    {},
  );
  const display = deriveToolRowDisplay(item, false);

  expect(display.parametersText).toContain('"tool_name": "read_context"');
  expect(display.parametersText).toContain('\n  "arguments": {');
});

test("既无调用正文也无原始参数的工具行不提供悬停参数", () => {
  const display = deriveToolRowDisplay(
    { ...toolItem("exec_command"), inputText: "", rawStart: {} },
    false,
  );

  expect(display.parametersText).toBeUndefined();
});

test("超长调用参数按上限截断并保留省略标记", () => {
  const display = deriveToolRowDisplay(
    newProtocolToolItem("write_file", { path: "a.txt", content: "x".repeat(4000) }, {}),
    false,
  );

  expect(display.parametersText?.endsWith("…")).toBe(true);
  expect(display.parametersText?.length).toBeLessThanOrEqual(1201);
});

test("仅真实的连接管理注册结果携带工作区和原注册身份，预览及同形的其它结果不提供动作", () => {
  const registration = { server_id: "server", registration_id: "frozen", display_name: "工具库", persistent: false, action: "register" };
  const result = { authorization_layer: "server", registration, target: { gateway_id: "gateway", workspace_id: "workspace" } };
  const project = (name: string, value: Record<string, unknown>) => deriveToolRowDisplay(
    newProtocolToolItem("invoke_extension_tool", { tool_name: name }, value), false).mcp;
  expect(project("connections.manage", result)).toEqual({ gatewayId: "gateway", workspaceId: "workspace", serverId: "server",
    registrationId: "frozen", displayName: "工具库", persistent: false });
  expect(project("other", result)).toBeUndefined();
  expect(project("connections.manage", { ...result, registration: undefined, preview: registration })).toBeUndefined();
  expect(project("connections.manage", { ...result, registration: { ...registration, registration_id: "" } })).toBeUndefined();
  expect(project("connections.manage", { ...result, registration: { ...registration, action: "remove" } })).toBeUndefined();
});
