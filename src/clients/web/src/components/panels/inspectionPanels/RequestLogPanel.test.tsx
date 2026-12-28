import { describe, expect, spyOn, test } from "bun:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import * as api from "../../../api/session/sessionMessages";
import {
  buildRequestLogKeyFlow,
  buildRequestLogKeyFlowFromOrderedLogs,
} from "../../../state/requestLogDisplay";
import { requestLogRecordFixture } from "../../../state/requestLogDisplay/requestLogRecordFixture";
import { RequestLogBody } from "./RequestLogCard";
import RequestLogPanel from "./RequestLogPanel";

describe("RequestLogPanel", () => {
  test("上游调用只展示已记录的字段，保留旧请求和失败详情", () => {
    const log = requestLogRecordFixture({
      request: { messages: [{ content: "本地消息" }] },
      upstream: { attempts: [
        { response: { usage: { total_tokens: 32 } } },
        { error: { code: "timeout" } },
        { request: { input: "旧请求" }, response: { output: "旧响应" } },
      ] },
    });
    const renderer = create(<RequestLogBody log={log} />);
    try {
      const upstream = renderer.root.findByProps({ className: "request-log-upstream" });
      act(() => upstream.findByType("button").props.onClick());
      const attempts = renderer.root.findAllByProps({ className: "request-log-upstream-attempt" });
      act(() => attempts.forEach(card => card.findByType("button").props.onClick()));
      expect(attempts.map(card => card.findAllByType("strong").map(label => label.children[0]))).toEqual([
        ["响应记录"], ["上游错误"], ["请求记录", "响应记录"],
      ]);
      expect(attempts.map(card => card.findAllByType("pre").map(pre => JSON.parse(String(pre.children[0])))))
        .toEqual([[{ usage: { total_tokens: 32 } }], [{ code: "timeout" }], [{ input: "旧请求" }, { output: "旧响应" }]]);
    } finally {
      act(() => renderer.unmount());
    }
  });

  test("有序日志的关键流转复用顺序且保留时间语义", () => {
    const older = requestLogRecordFixture({
      timestamp: 1,
      response: { result: [{ content: "较早回复" }] },
    });
    const newer = requestLogRecordFixture({
      timestamp: 2,
      response: { result: [{ content: "最新回复" }] },
    });
    const orderedLogs = [older, newer];
    const orderedFlow = buildRequestLogKeyFlowFromOrderedLogs(orderedLogs);

    expect(orderedFlow).toEqual(buildRequestLogKeyFlow([newer, older]));
    expect(orderedFlow.finalText).toBe("最新回复");
  });

  test("按 API 顺序渲染当前页并提供加载更早请求入口", () => {
    const logCount = 12;
    const html = renderToStaticMarkup(
      <RequestLogPanel
        apiPort={8011} workspaceId="workspace-test"
        logs={Array.from({ length: logCount }, (_, index) => {
          const timestamp = logCount - index;
          return { session_id: "ses_requests", recorded_at: timestamp, size_bytes: timestamp * 1024,
            file_name: `${timestamp}.json` };
        })}
        loading={false}
        error={null}
        loadedAt={null}
        sessionId="ses_requests"
        scopeKey="gw_demo:ses_requests"
        active
        onRetryRequestLogs={() => {}}
        onLoadOlderRequestLogs={() => {}}
      />,
    );

    expect(html).toContain("加载更早的请求");
    expect(html.indexOf("12.0 KiB")).toBeLessThan(html.indexOf("1.0 KiB"));
    expect(html).toContain('aria-expanded="false"');
  });

  test("加载失败时给出可见错误与重试入口，而不是只留一句失败文案", () => {
    const html = renderToStaticMarkup(
      <RequestLogPanel
        apiPort={8011} workspaceId="workspace-test"
        logs={[]}
        loading={false}
        error="请求超时: /api/v1/sessions/ses_requests/llm-request-logs"
        loadedAt={null}
        sessionId="ses_requests"
        scopeKey="gw_demo:ses_requests"
        active
        onRetryRequestLogs={() => {}}
      />,
    );

    expect(html).toContain('role="alert"');
    expect(html).toContain("请求超时");
    expect(html).toContain('aria-label="重试"');
  });

  test("隐藏时优先保留最近打开且预算内的正文，恢复时只补读已释放正文", async () => {
    const logs = [1.25, 1.25, 3, 0.5].map((size, index) => ({
      session_id: "ses_requests", recorded_at: index, size_bytes: size * 1024 * 1024,
      file_name: `request-${index}.json`,
    }));
    const read = spyOn(api, "getLLMRequestLog").mockImplementation(async (_port, _session, name) =>
      requestLogRecordFixture({ file_name: name, response: { result: [{ content: `模型回复 ${name}` }] } }));
    const panel = (active: boolean, scopeKey = "gw_demo:ses_requests", loadedAt: string | null = null) => <RequestLogPanel
      apiPort={8011} workspaceId="workspace-test" logs={logs} loading={false} error={null} loadedAt={loadedAt}
      sessionId="ses_requests" scopeKey={scopeKey} active={active} onRetryRequestLogs={() => {}} />;
    let renderer: ReactTestRenderer | undefined;
    try {
      await act(async () => { renderer = create(panel(true)); });
      const rows = () => renderer!.root.findAllByType("button")
        .filter((item) => item.props.className?.startsWith("request-log-card-summary"));
      for (let index = 0; index < logs.length; index++) {
        await act(async () => rows()[index].props.onClick());
      }
      expect(read).toHaveBeenCalledTimes(4);
      await act(async () => renderer!.root.findByProps({ className: "request-log-collapse-summary request-log-chain-action" }).props.onClick());
      expect(read).toHaveBeenCalledTimes(8);
      read.mockClear();
      const bodies = () => renderer!.root.findAllByProps({ className: "request-log-card-body" }).length;
      await act(async () => renderer!.update(panel(false)));
      expect(bodies()).toBe(2);
      expect(renderer!.root.findAllByProps({ className: "request-log-key-flow-list" })).toHaveLength(1);
      expect(read).not.toHaveBeenCalled();
      await act(async () => renderer!.update(panel(true)));
      expect(read.mock.calls.map(([, , name]) => name)).toEqual(["request-0.json", "request-2.json"]);
      expect(bodies()).toBe(4);
      await act(async () => renderer!.update(panel(true, "gw_demo:ses_requests", "2026-12-25T00:00:00Z")));
      expect(read).toHaveBeenCalledTimes(2);
      expect(bodies()).toBe(4);
      expect(renderer!.root.findAllByProps({ className: "request-log-key-flow-list" })).toHaveLength(1);
      await act(async () => rows()[1].props.onClick());
      expect(bodies()).toBe(3);
      await act(async () => renderer!.update(panel(true, "another-owner")));
      expect(bodies()).toBe(0);
    } finally {
      act(() => renderer?.unmount());
      read.mockRestore();
    }
  });
});
