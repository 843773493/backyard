import { describe, expect, test } from "bun:test";

import {
  encodeTerminalClientMessage,
  encodeTerminalServerMessage,
  normalizeTerminalClientMessage,
} from "@backyard/plugin-sdk/terminal-protocol";

describe("Terminal Protobuf JSON adapter", () => {
  test("attach oneof 传递本次一次性 grant", () => {
    const message = normalizeTerminalClientMessage({
      type: "attach",
      terminalId: "terminal_123",
      afterSequence: 4,
      grantToken: "current-one-use-grant",
    });

    expect(message).toEqual({
      type: "attach",
      terminalId: "terminal_123",
      afterSequence: 4,
      grantToken: "current-one-use-grant",
    });
  });

  test("客户端发送也经过同一个 Protobuf adapter", () => {
    expect(JSON.parse(encodeTerminalClientMessage({
      type: "detach",
      terminalId: "terminal_123",
    }))).toEqual({
      type: "detach",
      terminalId: "terminal_123",
    });
  });

  test("通过 Struct 保留未迁移的服务端扩展字段", () => {
    const message = {
      type: "resync",
      terminalId: "terminal_123",
      snapshot: {
        buffer: "hello",
        last_command_status: "running",
      },
    };

    expect(JSON.parse(encodeTerminalServerMessage(message))).toEqual(message);
  });
});
