import { expect, test } from "bun:test";
import { activityItemForGroup, type LiveActivityItem } from "./liveActivitySummary";
import { buildRenderGroups } from "./chatResponseGroups";
import { responseItemsToTimelineItems } from "./responseItems";
import { applyMessageStreamEvent, createMessageStreamState, messageStreamToResponseItems,
  messageStreamActivityItems, type MessageStreamDataEvent } from "../messageStream/index";

test("真实事件镜像按开始时间选择未结束工具，页外成员与正文顺序不抢占", () => {
  let state = createMessageStreamState("ses_test", "turn", "stream", "workspace::ses_test", "thr_test");
  let seq = 0;
  const emit = (type: MessageStreamDataEvent["type"], payload: Record<string, unknown>) => {
    state = applyMessageStreamEvent(state, {type, payload, event_seq: ++seq, event_id: `event-${seq}`,
      session_id: "ses_test", thread_id: "thr_test", turn_id: "turn", turn_stream_id: "stream", model_call_id: "model",
      emitted_at: "2026-11-26T00:00:10Z"});
  };
  for (const id of ["B", "A"]) emit("tool_call", {tool_call_id: id, tool_name: id, model_call_id: "model"});
  // 发布顺序 B、A，但源端真实开始 A、B。
  emit("tool.started", {tool_call_id: "B", tool_name: "B", tool_execution_id: "attempt-B",
    tool_invocation_id: "invocation-B", tool_attempt_id: "attempt-B", started_at: "2026-11-26T00:00:05Z", activity_timing: {elapsed_ms: 5000}});
  emit("tool.started", {tool_call_id: "A", tool_name: "A", tool_execution_id: "attempt-A",
    tool_invocation_id: "invocation-A", tool_attempt_id: "attempt-A", started_at: "2026-11-26T00:00:00Z", activity_timing: {elapsed_ms: 10000}});
  const groups = buildRenderGroups(responseItemsToTimelineItems(messageStreamToResponseItems(state)
    .filter(part => part.tool_call_id !== "A")));
  const group = groups[0];
  if (group.kind !== "work") throw new Error("缺少工作组");
  expect(activityItemForGroup(group, groups, messageStreamActivityItems(state))?.id).toBe("attempt-A");
  emit("tool.completed", {tool_call_id: "A", tool_name: "A", tool_execution_id: "attempt-A", status: "completed", outcome: "success"});
  expect(activityItemForGroup(group, groups, messageStreamActivityItems(state))).toMatchObject({id: "attempt-B", sampleCurrent: false});
  const uncertain: LiveActivityItem[] = [{id:"unknown",kind:"tool",sampleCurrent:false,modelCall:"model"}];
  expect(activityItemForGroup(group, groups, uncertain)).toBeUndefined();
});

test("空正文思考保留存在性，重试退出；无真实开始不猜选", () => {
  let state = createMessageStreamState("ses_test", "turn", "stream", "workspace::ses_test", "thr_test");
  const base = {session_id:"ses_test",thread_id:"thr_test",turn_id:"turn",turn_stream_id:"stream",model_call_id:"model"};
  state = applyMessageStreamEvent(state, {...base,type:"model.started",event_id:"e0",event_seq:1,payload:{model_call_id:"model",attempt:1}});
  state = applyMessageStreamEvent(state, {...base,type:"block.started",event_id:"e1",event_seq:2,
    emitted_at:"2026-11-26T00:00:00Z",payload:{block_id:"thinking",carrier_type:"thinking",activity_timing:{elapsed_ms:0}}});
  expect(messageStreamToResponseItems(state)).toHaveLength(1);
  expect(messageStreamActivityItems(state)).toHaveLength(1);
  state = applyMessageStreamEvent(state, {...base,type:"model.retrying",event_id:"e2",event_seq:3,payload:{model_call_id:"model"}});
  expect(messageStreamActivityItems(state)).toHaveLength(0);
});
