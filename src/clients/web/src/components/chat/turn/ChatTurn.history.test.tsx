import { describe, expect, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer, type ReactTestInstance } from "react-test-renderer";
import { renderToStaticMarkup } from "react-dom/server";
import ChatTurn from "./ChatTurn";
import { TurnActivitySummary } from "./TurnActivitySummary";
import { chatTurnProps, conversation } from "./chatTurnTestFixtures";
import { TranscriptTestView } from "../../../tests/fixtures/transcriptView";
import { conversationGroups, executionGroups } from "../../../state/timeline/chatResponseGroups";
import { mergeConversation } from "../../../state/conversations/conversationMerge";
import type { TurnResponseItem } from "../../../types/backend";
import { readProcessPage } from "../transcriptHistoryReading";
import { MessageSearchLocationContext } from "../messageSearchLocation";
import type { ThreadItemLocationDTO } from "@backyard/protocol/json/workspace/v2/public";

function reasoning(id: string, ordinal: number): TurnResponseItem {
  return {id:id, kind:"reasoning", projection:"detail", status:"completed", text:`正文 ${id}`,
    source:{item_id:id, item_sequence:ordinal, logical_item_ordinal:ordinal, message_sequence:ordinal, }};
}
function processButton(renderer: ReactTestRenderer) {
  return renderer.root.findAllByType("button").find(node => {
    const key = node.props["data-transcript-node"];
    return key && JSON.parse(key).source_ref.kind === "turn" && JSON.parse(key).slot === "header";
  })!;
}
async function click(button: ReactTestInstance) { await act(async () => button.props.onClick()); }

test("同一轮的定位和展示共用一次成员投影，补读新成员只重建对应范围", () => {
  let reads = 0;
  const members = Array.from({ length: 1024 }, (_, i) => ({
    ...reasoning(String(i), i), get text() { reads++; return "已读正文"; },
  }));
  const turn = { ...conversation("done"), responseItems: members };
  const report = { parts: members };
  const grouped = conversationGroups(turn);
  const internal = executionGroups(report);
  const firstReads = reads;
  expect(firstReads).toBeGreaterThanOrEqual(members.length);
  for (let index = 0; index < 60; index++) {
    expect(conversationGroups(turn)).toBe(grouped);
    expect(executionGroups(report)).toBe(internal);
  }
  expect(reads).toBe(firstReads);
  const next = { ...turn, responseItems: [reasoning("new", 1024)] };
  expect(conversationGroups(next)).not.toBe(grouped);
  expect(executionGroups(report)).toBe(internal);
  expect(reads).toBe(firstReads);
});

describe("ChatTurn 历史的三层过程", () => {
  test("根输入不可用时不复用旧气泡和重放动作，仍能看见原回答", () => {
    const previous = conversation("done");
    const persisted = { ...previous, userMessage: null, rootInputItemId: "root",
      historyGaps: [{ item_id: "root", logical_item_ordinal: 0, reason: "invalid_record" }] };
    const renderer = create(<TranscriptTestView>
      <ChatTurn {...chatTurnProps(mergeConversation(persisted, previous))} />
    </TranscriptTestView>);
    try {
      expect(renderer.root.findAllByProps({ "data-history-gap": "" })).toHaveLength(1);
      const markup = JSON.stringify(renderer.toJSON());
      expect(markup).toContain("原消息正文无法读取，已保留其余内容");
      expect(markup).not.toContain("原始问题");
      expect(markup).not.toContain("chat-user-bubble");
      expect(markup).toContain("原始回答");
    } finally { act(() => renderer.unmount()); }
  });

  test("同一版本的连续缺口在折叠和展开中只提示一次，不冒充可操作的历史成员", async () => {
    const value = conversation("done");
    value.activityStats = { duration_ms: 50, item_count: 2 };
    value.responseItems = [reasoning("before", 2), reasoning("after", 5), ...value.responseItems!];
    const render = (historyGaps = value.historyGaps) => <TranscriptTestView>
      <ChatTurn {...chatTurnProps({ ...value, historyGaps })} />
    </TranscriptTestView>;
    const renderer = create(render());
    const gap = (ordinal: number) => ({ item_id: `damaged-${ordinal}`, logical_item_ordinal: ordinal, reason: "invalid_record" });
    try {
      await act(async () => renderer.update(render([gap(4), gap(3), gap(3)])));
      const notes = () => renderer.root.findAllByProps({ "data-history-gap": "" });
      expect(notes()).toHaveLength(1);
      expect(JSON.stringify(renderer.toJSON())).toContain("部分历史记录无法读取，已保留其余内容");
      expect(JSON.stringify(renderer.toJSON())).not.toContain("damaged-");
      expect(JSON.stringify(renderer.toJSON())).toContain("原始回答");
      await click(processButton(renderer));
      const body = renderer.root.findByProps({className: "chat-thinking-body"});
      expect(body.children.map(row => typeof row === "string" ? row
        : row.props.group?.id ?? (row.findAllByProps({ "data-history-gap": "" }).length ? "gap" : undefined)))
        .toEqual(["work-before", "gap", "work-after"]);
      expect(notes()).toHaveLength(1);
      expect(renderer.root.findByProps({ "data-item-count": 2 })).toBeDefined();
      await act(async () => renderer.update(render([{ ...gap(3), logical_item_ordinal: null }, { ...gap(4), logical_item_ordinal: null }])));
      expect(notes()).toHaveLength(1);
      await act(async () => renderer.update(render([])));
      expect(notes()).toHaveLength(0);
    } finally { act(() => renderer.unmount()); }
  });

  test("补充输入在首次采用边界分隔工作组，搜索展开原气泡", async () => {
    const value = conversation("done");
    const itemId = "item-steer";
    value.supplementalInputs = [{ message_id: "steer", supplement_item_id: itemId, content: "补充😀原文", metadata: {}, attachments: [],
      created_at: "2026-11-29T00:00:00Z", logical_item_ordinal: 4, supplement_model_call_id: "after",
      steer: { operation_id: "op", item_id: itemId, message_id: "steer", session_id: value.sessionId,
        thread_id: "thread", execution_id: "execution", job_id: "job", turn_id: value.turnId!,
        status: "applied", revision: 2, created_at: "2026-11-29T00:00:00Z", after_model_call_id: "before", model_call_id: "after" } }];
    const old = reasoning("old", 2), next = reasoning("next", 6);
    value.activityStats = { duration_ms: 500, item_count: 2, groups: {
      [old.id]: { reasoning_count: 2, tool_count: 0, subcall_count: 0 },
    } };
    const notice: TurnResponseItem = { id: "context-after", kind: "context_notice", projection: "summary",
      source: { message_sequence: 0, turn_id: value.turnId! }, context_kind: "checkpoint_reminder",
      context_model_call_id: "after", context_anchor: "before_model_call", context_anchor_ordinal: 5,
      context_content_ref: { kind: "item", item_id: "notice-item" } };
    const earlierText: TurnResponseItem = { ...old, id: "earlier-text", kind: "final_text", final: true,
      text: "此前正文", source: { ...old.source, item_id: "earlier-text", model_call_id: "before", logical_item_ordinal: 3 } };
    value.responseItems = [
      { ...old, source: { ...old.source, model_call_id: "before", activity_group_item_id: old.id } },
      earlierText,
      { ...next, source: { ...next.source, model_call_id: "after", activity_group_item_id: old.id } },
      ...value.responseItems!,
      notice,
      { ...notice, id: "context-after-second-source", context_plan_ordinal: 1 },
    ];
    const renderer = create(<TranscriptTestView><ChatTurn {...chatTurnProps(value)} /></TranscriptTestView>);
    expect(JSON.stringify(renderer.toJSON())).not.toContain("补充😀原文");
    const render = <TranscriptTestView><MessageSearchLocationContext.Provider value={{
      close() {}, onMount() {}, message: { turn_id: value.turnId!,
        role: "user", content: "补充😀原文", reference: { item_id: itemId, item_sequence: 4,
          start_codepoint: 2, end_codepoint: 3 } },
    }}><ChatTurn {...chatTurnProps(value)} /></MessageSearchLocationContext.Provider></TranscriptTestView>;
    await act(async () => renderer.update(render));
    const body = renderer.root.findByProps({className: "chat-thinking-body"});
    const bubble = body.findByProps({"data-chat-item-id": itemId});
    expect(bubble.findByType("mark").children).toEqual(["😀"]);
    expect(bubble.findAllByProps({ role: "status" })).toHaveLength(0);
    expect(bubble.findAllByProps({ role: "img" }).some(node =>
      node.props["aria-label"] === "引导已加入请求")).toBe(true);
    const groups = body.findAllByProps({className: "chat-activity-group"});
    expect(groups).toHaveLength(2);
    expect(groups.map(group => group.findByProps({ className: "chat-activity-summary" }).children.join("")))
      .toEqual(["思考 1", "思考 1"]);
    expect(renderer.root.findAllByType("mark")).toHaveLength(1);
    expect(JSON.parse(groups[0].findByType("button").props["data-transcript-node"]).source_ref.id).toBe("old");
    expect(JSON.parse(groups[1].findByType("button").props["data-transcript-node"]).source_ref.id).toBe("next");
    expect(body.children.map(node => typeof node === "string" ? node : node.props.group?.id
      ?? node.props.input?.supplement_item_id ?? node.props.item?.kind))
      .toEqual(["group:old", "aggregated_text", itemId, "context_event", "work-next"]);
    const marker = body.findByProps({ className: "chat-context-marker" });
    const header = processButton(renderer);
    expect(marker.props["data-transcript-parent"]).toBe(header.props["data-transcript-node"]);
    const members = JSON.parse(header.props["data-transcript-members"]) as unknown[];
    expect(members.filter(member => JSON.stringify(member) === marker.props["data-transcript-node"])).toHaveLength(1);
    const html = JSON.stringify(renderer.toJSON());
    expect(html.indexOf("原始回答")).toBeGreaterThan(html.lastIndexOf("chat-activity-group"));
    renderer.unmount();
  });

  test("长 Turn 展开只读末页，主动读到过程顶部时按游标补一页", async () => {
    let value = conversation("done");
    value.activityStats = {duration_ms: 100, item_count: 261};
    value.responseItems = [reasoning("item_reasoning", 2), ...value.responseItems!];
    value.historyTruncated = true;
    value.activityOutline = undefined;
    const calls: Parameters<NonNullable<ReturnType<typeof chatTurnProps>["onLoadTurnDetails"]>>[] = [];
    const loadDetails: NonNullable<ReturnType<typeof chatTurnProps>["onLoadTurnDetails"]> = async (...args) => {
      calls.push(args);
      args[6]?.();
    };
    const render = () => <TranscriptTestView><ChatTurn {...chatTurnProps(value)} onLoadTurnDetails={loadDetails} /></TranscriptTestView>;
    let edgeTop = 300;
    const scroller = {scrollTop: 200, getBoundingClientRect: () => ({top: 0, bottom: 400}),
      querySelectorAll: () => [edge]} as unknown as HTMLElement;
    const edge = {closest: () => scroller, getBoundingClientRect: () => ({top: edgeTop, bottom: 500})};
    const renderer = create(render(), {
      createNodeMock: ({props}) => props["data-process-history-edge"] === "before" ? edge : null,
    });
    const preserve = () => { preserved++; };
    let preserved = 0;
    const label = {"aria-label": "加载更早内容"};
    expect(renderer.root.findAllByProps(label)).toHaveLength(0);
    expect(calls).toHaveLength(0);
    await click(processButton(renderer));
    expect(calls[0]![5]?.beforeCursor).toBeUndefined();
    value = {...value, activityOutline: {beforeCursor: "earlier-items"}};
    await act(async () => renderer.update(render()));
    expect(calls).toHaveLength(1);
    expect(readProcessPage(scroller, "before", 0, preserve)).toBe(false);
    edgeTop = 8;
    await act(async () => { expect(readProcessPage(scroller, "before", 0, preserve)).toBe(true); });
    expect(calls).toHaveLength(2);
    expect(calls[1]![5]?.beforeCursor).toBe("earlier-items");
    expect(preserved).toBe(1);
    await click(processButton(renderer));
    expect(readProcessPage(scroller, "before", 0, preserve)).toBe(false);
    expect(renderer.root.findAllByProps(label)).toHaveLength(0);
    expect(calls).toHaveLength(2);
    renderer.unmount();
  });

  test("摘要使用结构化用量，未报告用量不伪造零", () => {
    const value = conversation("done");
    value.activityStats = {duration_ms:16000,item_count:1};
    const renderer = create(<TranscriptTestView><TurnActivitySummary conversation={value} groups={[]} showRawDetails={false}
      usage={{modelUsage:{finalModelId:"provider/model"}, tokenUsage:{inputTokens:1_032_000,outputTokens:843,totalTokens:1_032_843,
        cacheReadInputTokens:387_000,modelCalls:1,reportedModelCalls:1}}} /></TranscriptTestView>);
    const description = processButton(renderer).props["aria-description"] as string;
    for (const detail of ["耗时 16.0s","Item 1 项","输入：1,032,000","输出：843","缓存命中 37.5%（387,000 / 1,032,000 输入 Token）","最后一次请求模型：provider/model"]) {
      expect(description).toContain(detail);
    }
    expect(renderer.root.findByProps({className:"chat-usage-total"}).children).toEqual(["Token 1.03M"]);
    expect(renderer.root.findByProps({className:"chat-usage-cache"}).children).toEqual(["缓存命中 37.5%"]);
    renderer.update(<TranscriptTestView><TurnActivitySummary conversation={value} groups={[]} showRawDetails={false}
      usage={{modelUsage:null, tokenUsage:{inputTokens:13_245,outputTokens:25,totalTokens:13_270,
        cacheReadInputTokens:0,modelCalls:1,reportedModelCalls:1}}} /></TranscriptTestView>);
    expect(renderer.root.findByProps({className:"chat-usage-total"}).children).toEqual(["Token 13.3k"]);
    expect(renderer.root.findByProps({className:"chat-usage-cache"}).children).toEqual(["缓存命中 0%"]);
    renderer.update(<TranscriptTestView><TurnActivitySummary conversation={value} groups={[]} showRawDetails={false}
      usage={{modelUsage:{finalModelId:"provider/model"},tokenUsage:null}} /></TranscriptTestView>);
    expect(processButton(renderer).props["aria-description"]).toContain("用量未报告");
    expect(renderer.root.findAllByProps({className:"chat-usage-total"})).toHaveLength(0);
    expect(renderer.root.findAllByProps({className:"chat-usage-cache"})).toHaveLength(0);
    renderer.unmount();
  });

  test("过程、连续活动组和单项逐层展开，迟到数据不重开已关闭的层", async () => {
    let value = conversation("done");
    value.responseItems = [reasoning("item_reasoning",2),...value.responseItems!];
    const render = () => <TranscriptTestView><ChatTurn {...chatTurnProps(value)} /></TranscriptTestView>;
    const renderer = create(render());
    expect(renderer.root.findAllByProps({className:"chat-activity-group"})).toHaveLength(0);
    await click(processButton(renderer));
    expect(renderer.root.findAllByProps({className:"chat-activity-item"})).toHaveLength(0);
    const group = renderer.root.findByProps({className:"chat-activity-group"});
    expect(group.findByProps({className:"chat-activity-summary"}).children).toEqual(["思考 1"]);
    await click(group.findByType("button"));
    expect(JSON.stringify(renderer.toJSON())).not.toContain("正文 item_reasoning");
    const item = renderer.root.findByProps({className:"chat-activity-item"});
    await click(item.findByType("button"));
    expect(JSON.stringify(renderer.toJSON())).toContain("正文 item_reasoning");
    await click(item.findByType("button"));
    value = {...value,responseItems:[{...value.responseItems![0],text:"迟到的正文"},...value.responseItems!.slice(1)]};
    await act(async () => renderer.update(render()));
    expect(JSON.stringify(renderer.toJSON())).not.toContain("迟到的正文");
    renderer.unmount();
  });

  test("旧绑定断线的轮廓失败不阻止新绑定读取，同版本失败不会重试循环", async () => {
    const requests: number[] = [];
    const render = (revision: number) => <TranscriptTestView>
      <TurnActivitySummary conversation={{ ...conversation("running"), activityOutline: undefined, sourceViewId: "view", sourceViewRevision: revision,
        turnId: "turn", turnStatus: "running", activityStats: { item_count: 3, duration_ms: null, awaitingOutline: true } }}
        groups={[]} showRawDetails={false} onLoadTurnDetails={async () => {
          requests.push(revision);
          if (revision === 1) throw new Error("旧绑定断线");
        }} />
    </TranscriptTestView>;
    let renderer!: ReactTestRenderer;
    await act(async () => { renderer = create(render(1)); });
    try {
      await act(async () => renderer.update(render(1)));
      expect(requests).toEqual([1]);
      await act(async () => renderer.update(render(2)));
      expect(requests).toEqual([1, 2]);
      expect(JSON.stringify(renderer.toJSON())).not.toContain("旧绑定断线");
    } finally { act(() => renderer.unmount()); }
  });

  test("轻量历史补齐轮廓后合计思考正文和摘要，工具组保留原顺序", async () => {
    let value = conversation("done");
    const final = value.responseItems![0];
    const thought = reasoning("thought", 2);
    const summaryItem = reasoning("summary", 3);
    const summary: TurnResponseItem = {...summaryItem, kind:"reasoning_summary", projection:"summary", text:"摘要可见",
      source:{...summaryItem.source, activity_group_item_id:thought.id}};
    const call: TurnResponseItem = {id:"call", kind:"tool_call", projection:"summary", status:"completed",
      tool_name:"read_file", tool_call_id:"tool_1", source:{item_id:"call", message_sequence:4,
        logical_item_ordinal:4, activity_group_item_id:thought.id}};
    const middle: TurnResponseItem = {...reasoning("middle", 5), kind:"text", text:"工具之间的正文"};
    const laterCall: TurnResponseItem = {...call, id:"later", tool_call_id:"tool_2", source:{item_id:"later",
      message_sequence:6, logical_item_ordinal:6, activity_group_item_id:"later"}};
    value = {...value, activityOutline:undefined, responseItems:[summary, call, middle, laterCall, final]};
    const calls: Parameters<NonNullable<ReturnType<typeof chatTurnProps>["onLoadTurnDetails"]>>[] = [];
    const loadDetails: NonNullable<ReturnType<typeof chatTurnProps>["onLoadTurnDetails"]> = async (...args) => { calls.push(args); };
    const render = () => <TranscriptTestView><ChatTurn {...chatTurnProps(value)} onLoadTurnDetails={loadDetails} /></TranscriptTestView>;
    const renderer = create(render());
    const groups = () => renderer.root.findAllByProps({className:"chat-activity-group"});
    const labels = () => groups().map(group => group.findAllByProps({className:"chat-activity-summary"})[0].children.join(""));
    await click(processButton(renderer));
    expect(labels()).toEqual(["工具 1", "工具 1"]);
    expect(calls.map(args => args[3])).toEqual([["activity_outline", "assistant_text"]]);

    value = {...value, activityStats: {duration_ms: 500, item_count: 5, groups: {
      [thought.id]: { reasoning_count: 2, tool_count: 1, subcall_count: 0 },
      later: { reasoning_count: 0, tool_count: 1, subcall_count: 0 },
    }}};
    await act(async () => renderer.update(render()));
    expect(labels()).toEqual(["思考 2 · 工具 1", "工具 1"]);
    value = {...value, activityOutline:{beforeCursor:null}, responseItems:[
      {...thought, projection:"summary", text:"", source:{...thought.source, activity_group_item_id:thought.id}},
      summary, call, middle, laterCall, final,
    ]};
    await act(async () => renderer.update(render()));
    expect(labels()).toEqual(["思考 2 · 工具 1", "工具 1"]);
    const html = JSON.stringify(renderer.toJSON());
    expect(html.indexOf("工具之间的正文")).toBeGreaterThan(html.indexOf("思考 2 · 工具 1"));
    expect(html.indexOf("工具之间的正文")).toBeLessThan(html.lastIndexOf('"工具 1"'));
    await click(groups()[0].findByType("button"));
    const thinkingItems = () => groups()[0].findAll(node => node.type === "section" && node.props.className === "chat-activity-item");
    expect(thinkingItems()).toHaveLength(2);
    await click(thinkingItems()[1].findByType("button"));
    expect(calls[1]?.[5]?.itemIds).toEqual([summary.id]);
    value = {...value, responseItems:value.responseItems!.map(part => part.id === summary.id
      ? {...summary, projection:"detail"} : part)};
    await act(async () => renderer.update(render()));
    expect(thinkingItems()).toHaveLength(2);
    expect(JSON.stringify(renderer.toJSON())).toContain("摘要可见");
    expect(calls).toHaveLength(2);
    renderer.unmount();
  });

  test("交错回执合行后只补读该工具的输入和结果，并保留结果独立定位", async () => {
    const value = conversation("done");
    const call: TurnResponseItem = {id:"call",kind:"tool_call",projection:"summary",status:"completed",tool_name:"read_file",tool_call_id:"tool_1",
      source:{item_id:"item_call",item_sequence:2,message_sequence:2,call_index:0,assistant_message_sequence:2}};
    const result: TurnResponseItem = {...call,id:"result",kind:"tool_result",source:{...call.source,item_id:"item_result",item_sequence:3,message_sequence:3}};
    value.responseItems = [call,reasoning("item_between",3),result,...value.responseItems!];
    value.activityOutline = undefined;
    const calls: Parameters<NonNullable<ReturnType<typeof chatTurnProps>["onLoadTurnDetails"]>>[] = [];
    const renderer = create(<TranscriptTestView><ChatTurn {...chatTurnProps(value)} onLoadTurnDetails={async (...args) => {calls.push(args);}} /></TranscriptTestView>);
    await click(processButton(renderer));
    expect(calls).toHaveLength(1);
    expect(calls[0]![3]).toEqual(["activity_outline","assistant_text"]);
    await click(renderer.root.findByProps({className:"chat-activity-group"}).findByType("button"));
    expect(calls).toHaveLength(1);
    await click(renderer.root.findByProps({className:"chat-tool-summary"}));
    expect(calls).toHaveLength(2);
    expect(calls[1]![5]).toEqual({sourceViewId:"view_fixture",sourceViewRevision:1,executionId:undefined,itemIds:["item_call","item_result"]});
    expect(calls[1]![3]).toContain("tool_result");
    const toolNodes = renderer.root.findAll(node => node.type === "div" && node.props["data-transcript-node"])
      .map(node => JSON.parse(node.props["data-transcript-node"]));
    expect(toolNodes).toContainEqual({source_ref:{kind:"item",id:"item_call"},slot:"tool_input"});
    expect(toolNodes).toContainEqual({source_ref:{kind:"item",id:"item_result"},slot:"tool_output"});
    await click(processButton(renderer));
    expect(renderer.root.findAllByProps({className:"chat-tool-summary"})).toHaveLength(0);
    renderer.unmount();
  });

  test("中间文本、压缩、活动组保留 canonical 顺序，final 始终独立", async () => {
    const value = conversation("done");
    value.responseItems![0] = {...value.responseItems![0],source:{...value.responseItems![0].source,item_id:"final"}};
    value.responseItems = [reasoning("before",2),
      {...reasoning("middle",3),kind:"text",text:"普通中间文本"},
      {...reasoning("compaction",4),kind:"compaction_summary",text:"压缩正文"},
      reasoning("after",5),...value.responseItems!];
    const renderer = create(<TranscriptTestView><ChatTurn {...chatTurnProps(value)} /></TranscriptTestView>);
    const members = JSON.parse(processButton(renderer).props["data-transcript-members"]);
    expect(members).toContainEqual({source_ref:{kind:"item",id:"compaction"},slot:"body"});
    expect(members.some((member: {source_ref:{id:string}}) => member.source_ref.id === "final")).toBe(false);
    expect(JSON.stringify(renderer.toJSON())).toContain("原始回答");
    expect(JSON.stringify(renderer.toJSON())).not.toContain("普通中间文本");
    await click(processButton(renderer));
    const kinds = renderer.root.findByProps({className:"chat-thinking-body"}).children
      .filter((node): node is Exclude<typeof node,string> => typeof node !== "string")
      .map(node => node.props.group?.kind ?? node.props.item?.partKind);
    expect(kinds).toEqual(["work","markdown","compaction","work"]);
    expect(JSON.stringify(renderer.toJSON())).toContain("普通中间文本");
    expect(JSON.stringify(renderer.toJSON())).not.toContain("正文 before");
    const compactionHeader = renderer.root.findByProps({className:"chat-compaction-summary"}).findByType("button");
    expect(JSON.parse(compactionHeader.props["data-transcript-members"])).toEqual([
      {source_ref:{kind:"item",id:"compaction"},slot:"body"}, {source_ref:{kind:"item",id:"compaction"},slot:"header"},
    ]);
    await click(renderer.root.findAllByProps({className:"chat-activity-group"})[0].findByType("button"));
    const reasoningHeader = renderer.root.findAllByProps({className:"chat-activity-item"})[0].findByType("button");
    expect(JSON.parse(reasoningHeader.props["data-transcript-members"])).toEqual([
      {source_ref:{kind:"item",id:"before"},slot:"body"}, {source_ref:{kind:"item",id:"before"},slot:"header"},
    ]);
    expect(renderer.root.findAllByProps({"aria-label":"模型回复"})).toHaveLength(2);
    renderer.unmount();
  });

  test.each(["process", "group", "reasoning", "tool", "compaction"] as const)("显式定位后手动收起 %s，迟到数据和重新挂载不重开，新定位仍可打开", async layer => {
    let value = conversation("done");
    const part: TurnResponseItem = {...reasoning("target",2),
      ...(layer === "compaction" ? {kind:"compaction_summary" as const}
        : layer === "tool" ? {kind:"tool_call" as const,tool_name:"read_file",tool_call_id:"tool-1",arguments:'{"path":"a.ts"}'} : {})};
    value.responseItems = [part,...value.responseItems!];
    const location: ThreadItemLocationDTO = {item_id:"target",semantic_kind:layer === "tool" ? "tool_call" : "assistant_output",
      turn_id:"turn_fixture",execution_id:"exec",byte_length:12};
    let navigate!: (target: ThreadItemLocationDTO) => void;
    let closed = 0;
    let childKey = "initial";
    function Harness() {
      const [target,setTarget] = React.useState<ThreadItemLocationDTO | undefined>(location);
      navigate = setTarget;
      return <TranscriptTestView><MessageSearchLocationContext.Provider value={{item:target,
        close:() => {closed++;setTarget(undefined);},onMount:() => {}}}>
        <ChatTurn key={childKey} {...chatTurnProps(value)} />
      </MessageSearchLocationContext.Provider></TranscriptTestView>;
    }
    let renderer!: ReactTestRenderer;
    await act(async () => {renderer = create(<Harness />);});
    const header = () => layer === "process" ? processButton(renderer)
      : layer === "tool" ? renderer.root.findByProps({className:"chat-tool-summary"})
      : renderer.root.findByProps({className:layer === "group" ? "chat-activity-group"
        : layer === "compaction" ? "chat-compaction-summary" : "chat-activity-item"}).findAllByType("button")[0];
    expect(header().props["aria-expanded"]).toBe(true);
    await click(header());
    expect(closed).toBe(1);
    expect(header().props["aria-expanded"]).toBe(false);
    value = {...value,responseItems:value.responseItems!.map(entry => ({...entry,text:"迟到正文"}))};
    await act(async () => renderer.update(<Harness />));
    expect(header().props["aria-expanded"]).toBe(false);
    childKey = "remounted";
    await act(async () => renderer.update(<Harness />));
    expect(header().props["aria-expanded"]).toBe(false);
    await act(async () => navigate({...location}));
    expect(header().props["aria-expanded"]).toBe(true);
    renderer.unmount();
  });

  test("定位独立 final 不打开无关过程", async () => {
    const value = conversation("done");
    value.responseItems = [reasoning("thinking",2),{...value.responseItems![0],source:{message_sequence:3,item_id:"final",}}];
    const location: ThreadItemLocationDTO = {item_id:"final",semantic_kind:"assistant_output",turn_id:"turn_fixture",
      execution_id:"exec",byte_length:12};
    let renderer!: ReactTestRenderer;
    await act(async () => { renderer = create(<TranscriptTestView><MessageSearchLocationContext.Provider value={{item:location,close:()=>{},onMount:()=>{}}}>
      <ChatTurn {...chatTurnProps(value)} /></MessageSearchLocationContext.Provider></TranscriptTestView>); });
    expect(processButton(renderer).props["aria-expanded"]).toBe(false);
    expect(JSON.stringify(renderer.toJSON())).toContain("原始回答");
    renderer.unmount();
  });

  test("成功终态随历史最终正文一起收起过程", async () => {
    let value = conversation("running", "job_completed");
    const finalOutput = value.responseItems![0];
    value.displayMode = "live";
    value.messageStream = {connectionStatus:"connected",streamStatus:"open",lastEventSeq:1,failure:null,resumable:true};
    value.responseItems = [reasoning("running_reasoning",2)];
    const render = () => <TranscriptTestView><ChatTurn {...chatTurnProps(value)} /></TranscriptTestView>;
    const renderer = create(render());
    expect(processButton(renderer).props["aria-expanded"]).toBe(true);
    value = {...value,status:"done"};
    await act(async () => renderer.update(render()));
    expect(processButton(renderer).props["aria-expanded"]).toBe(true);
    value = {...value,turnStatus:"completed"};
    await act(async () => renderer.update(render()));
    expect(processButton(renderer).props["aria-expanded"]).toBe(true);
    expect(JSON.stringify(renderer.toJSON())).not.toContain("原始回答");
    value = {...value,displayMode:"history",responseItems:[...value.responseItems!,finalOutput]};
    await act(async () => renderer.update(render()));
    expect(processButton(renderer).props["aria-expanded"]).toBe(false);
    expect(JSON.stringify(renderer.toJSON())).toContain("原始回答");
    await click(processButton(renderer));
    await act(async () => renderer.update(render()));
    expect(processButton(renderer).props["aria-expanded"]).toBe(true);
    renderer.unmount();
  });

  test("零活动不创建空展开区，encrypted-only 仍有可展开的存在性", async () => {
    let value = conversation("done");
    value.activityStats = {duration_ms:50,item_count:0};
    const render = () => <TranscriptTestView><ChatTurn {...chatTurnProps(value)} /></TranscriptTestView>;
    const renderer = create(render());
    expect(processButton(renderer).props.disabled).toBe(true);
    expect(renderer.root.findAllByProps({className:"chat-thinking-body"})).toHaveLength(0);
    value = {...value,responseItems:[{...reasoning("encrypted",2),kind:"reasoning_encrypted",text:""}]};
    await act(async () => renderer.update(render()));
    await click(processButton(renderer));
    await click(renderer.root.findByProps({className:"chat-activity-group"}).findByType("button"));
    await click(renderer.root.findByProps({className:"chat-activity-item"}).findByType("button"));
    expect(JSON.stringify(renderer.toJSON())).toContain("已隐藏");
    renderer.unmount();
  });

  test("失败、超时、中断保留真实原因，工具失败不升级为整轮失败", () => {
    const value = conversation("done");
    value.responseItems = [{...reasoning("tool",2),kind:"tool_call",status:"failed",tool_call_id:"call",tool_name:"read_file",text:"Permission denied"}];
    const render = () => renderToStaticMarkup(<TranscriptTestView><ChatTurn {...chatTurnProps(value)} /></TranscriptTestView>);
    expect(render()).not.toContain('data-status-kind="turn-failed"');
    value.turnStatus = "failed";
    value.turnFailure = {code:"unknown_error",message:"embedding.model_ref: Field required",details:{stage:"execution"}};
    expect(render()).toContain("embedding.model_ref: Field required");
    expect(render()).toContain('data-status-kind="turn-failed"');
    value.turnStatus = "timed_out";
    expect(render()).toContain('data-status-kind="turn-timed-out"');
    value.turnStatus = "cancelled";
    value.responseItems = [{...reasoning("partial",2),kind:"text",partial:true,completion_reason:"user_interrupt"}];
    expect(render()).toContain('data-status-kind="user-interrupted"');
    expect(render()).not.toContain("重试失败轮次");
  });
});
