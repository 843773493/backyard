import { useRealtimeSocket } from "../../../../../../tests/harness/js/realtime-socket";
useRealtimeSocket();
import { afterEach, expect, test } from "bun:test";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { useUserQuestions } from "./useUserQuestions";
import { subscribeUserQuestionSummary, type UserQuestionOwner, type UserQuestionSummaryDTO } from "../../api/userQuestions";

const originalFetch = globalThis.fetch;
let renderer: ReactTestRenderer;
let stopAttention: (() => void) | undefined;
afterEach(() => { stopAttention?.(); stopAttention = undefined; act(() => renderer?.unmount()); globalThis.fetch = originalFetch; });

test("折叠只订阅摘要，展开分页与逐条删除，切换 Thread 废弃旧请求", async () => {
  const owner: UserQuestionOwner = { port: 49617, sessionId: "ses_questions", threadId: "thr_main",
    workspaceKey: gatewayWorkspaceKey({ gatewayId: "gateway_00000000000040008000000000000001", workspaceId: "00000000-0000-4000-8000-000000000001" }) };
  let expanded = false, target = owner;
  let value!: ReturnType<typeof useUserQuestions>;
  const errors: string[] = [], requests: string[] = [];
  const report = (message: string) => errors.push(message);
  const streams = new Map<string, (summary: UserQuestionSummaryDTO) => void>();
  let rev = 1, count = 2;
  let createdAfterClear = false;
  const clearReceipt = Promise.withResolvers<Response>();
  const lostReceipt = Promise.withResolvers<Response>();
  let clearRequests = 0;
  const summary = () => ({ session_id: owner.sessionId, thread_id: owner.threadId, revision: rev, count });
  const json = (data: unknown) => Response.json({ code: 0, message: "ok", request_id: "question-test", data });
  globalThis.fetch = Object.assign(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input));
    if (url.pathname.endsWith("/local-credential")) return json({ token: "test-token" });
    requests.push(`${init?.method ?? "GET"} ${url.pathname}${url.search}`);
    if (url.pathname.endsWith("/questions/events")) {
      const threadId = url.pathname.split('/').at(-3)!;
      return new Response(new ReadableStream<Uint8Array>({ start(controller) {
        streams.set(threadId, data => controller.enqueue(new TextEncoder().encode(JSON.stringify({ type: "event", event: "changed", id: null, data: data }) + "\n")));
      } }), { headers: { "Content-Type": "application/x-ndjson" } });
    }
    if (init?.method === "DELETE") {
      if (url.pathname.endsWith("/questions")) return (++clearRequests === 1 ? clearReceipt : lostReceipt).promise;
      count = 1; rev++; return json({ ...summary(), deleted_id: "older" });
    }
    const older = url.searchParams.has("before");
    if (createdAfterClear) return json({ ...summary(), items: [{ question_id: "new-after-clear", sequence: 3,
      markdown: "新的留言", turn_id: null, created_at: "2026-11-17T00:00:00Z" }], next_before: null });
    return json({ ...summary(), items: [{ question_id: older ? "older" : "newer", sequence: older ? 1 : 2,
      markdown: "**请稍后阅读**", turn_id: null, created_at: "2026-11-17T00:00:00Z" }], next_before: older ? null : 2 });
  }, { preconnect: originalFetch.preconnect });
  function Harness() { value = useUserQuestions(target, expanded, report); return null; }
  await act(async () => { renderer = create(<Harness />); });
  const firstStream = [...streams.values()][0]!;
  await act(async () => firstStream(summary()));
  expect(value.count).toBe(2);
  expect(value.items).toEqual([]);
  let attentionCount = -1;
  stopAttention = subscribeUserQuestionSummary(owner, {
    summary: value => { attentionCount = value.count; },
    error: error => { errors.push(String(error)); },
  });
  expect(attentionCount).toBe(2);
  expect(requests).toEqual([`GET /api/v1/sessions/${owner.sessionId}/threads/${owner.threadId}/questions/events`]);
  await act(async () => { expanded = true; renderer.update(<Harness />); });
  expect(value.items.map(item => item.question_id)).toEqual(["newer"]);
  await act(async () => value.loadMore());
  expect(value.items.map(item => item.question_id)).toEqual(["newer", "older"]);
  expect(value.hasMore).toBe(false);
  await act(async () => value.remove("older"));
  expect(value.count).toBe(1);
  expect(value.items.map(item => item.question_id)).toEqual(["newer"]);
  expect(requests.filter(path => path.startsWith("GET") && !path.endsWith("/events"))).toHaveLength(2);
  expect(requests.filter(path => path.startsWith("DELETE"))).toHaveLength(1);
  let clearing!: Promise<void>;
  await act(async () => { clearing = value.remove(); });
  expect(value.count).toBe(0);
  const cleared = { ...summary(), revision: 3, count: 0, cleared_through: 2 };
  // 清空的实时帧丢失，先收到更高版本的新留言，最后才收到清空回执。
  await act(async () => {
    createdAfterClear = true;
    rev = 4;
    firstStream(summary());
  });
  expect(value.items.map(item => item.question_id)).toEqual(["new-after-clear"]);
  expect(value.count).toBe(1);
  await act(async () => { clearReceipt.resolve(json(cleared)); await clearing; });
  expect(value.items.map(item => item.question_id)).toEqual(["new-after-clear"]);
  expect(value.count).toBe(1);

  // 只读到新摘要；它能确认当前集合为空，不能确认是哪次操作清空的。
  let lost!: Promise<unknown>;
  await act(async () => { lost = value.remove().catch(error => error); });
  await act(async () => { rev++; count = 0; firstStream(summary()); });
  await act(async () => {
    lostReceipt.resolve(Response.json({ detail: "清空回执丢失" }, { status: 503 }));
    expect(await lost).toBeInstanceOf(Error);
  });
  expect(value.count).toBe(0);
  expect(value.items).toEqual([]);
  expect(value.hasMore).toBe(false);
  expect(value.removeFailed).toBe(true);
  expect(clearRequests).toBe(2);
  await act(async () => { target = { ...owner, threadId: "thr_other" }; renderer.update(<Harness />); });
  expect(value.count).toBe(0);
  expect(value.items).toEqual([]);
  await act(async () => firstStream({ ...summary(), revision: rev + 1, count: 1 }));
  expect(attentionCount).toBe(1);
  expect(value.count).toBe(0);
  expect(requests.filter(path => path === `GET /api/v1/sessions/${owner.sessionId}/threads/${owner.threadId}/questions/events`)).toHaveLength(1);
  expect(errors).toEqual(["清空回执丢失"]);
});
