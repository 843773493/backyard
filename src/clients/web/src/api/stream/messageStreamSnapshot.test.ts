import { describe, expect, test } from "bun:test";
import { validateMessageStreamSnapshotPayload } from "./messageStreamSnapshot";

function minimalSnapshot(): Record<string, unknown> {
  return {
    snapshot_seq: 4, stream_epoch: "epoch",
    stream_status: "open",
    agent_loop_status: "running",
    current_attempt: 1,
    blocks: [],
    tool_executions: [],
    tool_calls: [],
    model_calls: [],
    activities: [],
    resource_refs: [],
    resumable: true,
  };
}

describe("消息流快照 DTO", () => {
  test("接受最小公共快照", () => {
    expect(validateMessageStreamSnapshotPayload(minimalSnapshot()).snapshot_seq).toBe(4);
  });

  test("拒绝非法 stream_status", () => {
    expect(() => validateMessageStreamSnapshotPayload({
      ...minimalSnapshot(),
      stream_status: "done",
    })).toThrow("stream_status 非法");
  });

  test("拒绝缺少公共数组", () => {
    const snapshot = minimalSnapshot();
    delete snapshot.activities;
    expect(() => validateMessageStreamSnapshotPayload(snapshot)).toThrow("activities 必须是数组");
  });

  test("拒绝协议外顶层字段", () => {
    expect(() => validateMessageStreamSnapshotPayload({
      ...minimalSnapshot(),
      unknown: true,
    })).toThrow("包含未知字段");
  });

  test("拒绝数组载荷：复用 utils.isRecord 的“非数组对象”语义", () => {
    expect(() => validateMessageStreamSnapshotPayload([])).toThrow("消息流快照必须是对象");
    expect(() => validateMessageStreamSnapshotPayload(null)).toThrow("消息流快照必须是对象");
    expect(() => validateMessageStreamSnapshotPayload("snapshot")).toThrow("消息流快照必须是对象");
  });
});
