import "fake-indexeddb/auto";
import { afterEach, beforeEach, expect, spyOn, test } from "bun:test";
import { installSessionApiFetchMock, unwrapSessionApiFetch } from "../../api/session/sessionApiFetchMock";
import { MessageSubmissionRejectedError, MessageSubmissionUnknownError, reconcileMessageSubmissions, sendUserMessage, submitFrozenMessage } from "../../api/session/sessionMessages";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { acceptLocalTurn, hasLocalTurnText, localTurnInput, observedSubmissions, submissionConversation } from "./projection";
import type { ComposerInputAccepted, MessageRunRequest } from "../../types/backend";
import { installWindowWithTimers, restoreGlobalDescriptor } from "../../tests/testGlobals";
import { openBrowserViewDatabase, readBrowserView, updateBrowserView } from "../browserViewStore";
import { attachmentsFromMessage, composerAttachmentInput } from "../composerDrafts/attachments";
import { readComposerDraft, readComposerInputs, updateComposerDraft, updateComposerInputs, waitForComposerAttachments } from "../composerDrafts/storage";
import { acceptMessageSubmission, freezeMessageSubmission, loadMessageSubmissions, messageSubmissionKey, rejectMessageSubmission,
  releaseMessageSubmission, resubmitRejectedMessage, type MessageSubmissionOwner } from "./storage";

async function writeComposerDraft(key: string | null, content: string): Promise<void> {
  await updateComposerDraft(key, draft => ({ ...draft, revision: crypto.randomUUID(), content }));
}

const workspaceKey = gatewayWorkspaceKey({ gatewayId: "gateway-submission", workspaceId: "00000000-0000-4000-8000-000000000077" });
const PORT = 48677;
let owner: MessageSubmissionOwner;
let restoreWindow: () => void;
const storageDescriptor = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
const transferRoot = "/api/v1/workspace/files/transfers";
const nativeFetch = globalThis.fetch;

beforeEach(() => {
  owner = { workspaceKey, sessionId: "ses_submission", threadId: `thr_${crypto.randomUUID()}` };
  Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: { getItem: () => "test-transfer-client" } });
  restoreWindow = installWindowWithTimers({ port: String(PORT), origin: `http://127.0.0.1:${PORT}` });
});
afterEach(async () => {
  unwrapSessionApiFetch(); restoreWindow(); restoreGlobalDescriptor("sessionStorage", storageDescriptor);
  await updateBrowserView(messageSubmissionKey(owner), () => undefined);
});

function input(): MessageRunRequest {
  return { operation_id: `op_${crypto.randomUUID()}`, message: { role: "user", content: "输入A", attachments: [
    { file_id: "inline-a", name: "a.txt", content_type: "text/plain", data_url: "data:text/plain;base64,QQ==" },
    { file_id: "inline-b", name: "b.txt", content_type: "text/plain", data_url: "data:text/plain;base64,Qg==" },
  ], metadata: {} }, run: { mode: "single_agent", agent_id: "default", response_mode: "stream", async: true, delivery: "start_or_steer_turn" } };
}
function receipt(operationId: string): ComposerInputAccepted {
  return { operation_id: operationId, message_id: "msg_canonical", session_id: owner.sessionId,
    thread_id: owner.threadId, disposition: "pending_steering", delivery: "start_or_steer_turn", received_commit_id: 2,
    revision: 4, job_id: null, turn_id: null, execution_id: null, assembly_id: null };
}
function response(data: unknown) { return Response.json({ code: 0, request_id: "req_submission", data }); }
function unknown(operationId: string) { return response({ session_id: owner.sessionId, thread_id: owner.threadId, operation_id: operationId, status: "unknown", accepted: null }); }

test("首次POST之前完整冻结输入，草稿B与清空不改变A及有序附件", async () => {
  const request = input();
  const draftKey = `submission-draft-${owner.threadId}`;
  await writeComposerDraft(draftKey, request.message.content);
  let sent: MessageRunRequest | undefined;
  const files = new Map<string, { path: string; hashes: string[] }>();
  installSessionApiFetchMock(async ({ method, init, path, url }) => {
    if (url.startsWith("data:")) return nativeFetch(url);
    if (path === transferRoot + "/attachments") {
      const data = JSON.parse(String(init?.body));
      files.set(data.operation_id, data.file);
      return response({ state: "receiving" });
    }
    if (path.startsWith(transferRoot + "/")) {
      const [id, suffix] = path.slice(transferRoot.length + 1).split(/\/(.*)/u);
      const file = files.get(id)!;
      if (suffix === "claim") return response({ sender: "test-sender" });
      if (suffix === "parts/0/handshake") return response({ missing: file.hashes });
      if (suffix === "parts/0/chunk") {
        expect(await (init!.body as Blob).text()).toBe(file.path === "a.txt" ? "A" : "B");
        return response({ confirmed: file.hashes[0] });
      }
      if (suffix === "complete") return response({ state: "committed" });
      expect(method).toBe("GET");
      return response({ result: { file_id: `backyard://attachments/${file.path}`,
        directory_uri: `backyard://attachments/${file.path}/`, name: file.path } });
    }
    expect(method).toBe("POST");
    sent = JSON.parse(String(init?.body)) as MessageRunRequest;
    const records = await loadMessageSubmissions(owner);
    expect(records).toHaveLength(1);
    expect(records[0]!.request).toEqual(sent);
    await writeComposerDraft(draftKey, "草稿B");
    await writeComposerDraft(draftKey, "");
    return response(receipt(sent.operation_id));
  });
  await sendUserMessage(PORT, owner.sessionId, request.message.content, "default", request.message.attachments,
    workspaceKey, "start_or_steer_turn", owner.threadId, request.operation_id);
  expect(sent?.message.content).toBe("输入A");
  expect(sent?.message.attachments?.map(attachment => attachment.name)).toEqual(["a.txt", "b.txt"]);
  expect(sent?.run.delivery).toBe("start_or_steer_turn");
  expect((await readComposerDraft(draftKey)).content).toBe("");
  expect(await loadMessageSubmissions(owner)).toEqual([]);
});

test("冻结失败不发网络请求，原草稿保持", async () => {
  let requests = 0;
  installSessionApiFetchMock(() => { requests += 1; throw new Error("不应发送"); });
  const database = await openBrowserViewDatabase();
  const transaction = spyOn(database, "transaction").mockImplementation(() => { throw new DOMException("存储已满", "QuotaExceededError"); });
  try {
    await expect(sendUserMessage(PORT, owner.sessionId, "必须保留", "default", [], workspaceKey, "after_execution", owner.threadId))
      .rejects.toThrow("存储已满");
    expect(requests).toBe(0);
  } finally { transaction.mockRestore(); }
});

test("等待附件沿原身份从草稿移交，另一窗口及过时的附件不能推进提交", async () => {
  const scope = `waiting-attachment-${owner.threadId}`;
  const client = "test-transfer-client";
  const request = input();
  request.run.delivery = "after_execution";
  const attachment = { file_id: "transfer", slotId: "file", mediaKind: "file" as const,
    uploadState: "paused" as const, transfer: { resultKey: "original" } };
  await updateComposerDraft(scope, draft => ({ ...draft, revision: "intended", content: request.message.content, attachments: [attachment] }));
  const entry = { id: "waiting", operationId: request.operation_id, content: request.message.content,
    attachments: [attachment], skills: [], state: "editing" as const, waitingClientId: client };
  await expect(waitForComposerAttachments(scope, { ...entry, draftRevision: "stale" })).rejects.toThrow("草稿已变化");
  expect((await readComposerInputs(scope)).entries).toEqual([]);
  await waitForComposerAttachments(scope, { ...entry, draftRevision: "intended" });
  expect((await readComposerDraft(scope)).content).toBe("");
  await writeComposerDraft(scope, "新草稿");
  expect((await readComposerInputs(scope)).entries[0]).toMatchObject({
    operationId: request.operation_id, state: "waiting_attachments", attachments: [attachment],
  });
  await expect(freezeMessageSubmission(owner, request, scope, client)).rejects.toThrow("仍在等待附件");
  request.message.attachments = [{ file_id: "saved", directory_uri: "backyard://attachment/saved" }];
  await updateComposerInputs(scope, entries => entries.map(item => ({ ...item,
    attachments: [{ ...request.message.attachments![0]!, slotId: "file", mediaKind: "file" }] })));
  await expect(freezeMessageSubmission(owner, request, scope, "another-window")).rejects.toThrow("仍在等待附件");
  await expect(freezeMessageSubmission(owner, {
    ...request, message: { ...request.message, attachments: [{ file_id: "wrong", directory_uri: "backyard://attachment/wrong" }] },
  }, scope, client)).rejects.toThrow("仍在等待附件");
  expect(await loadMessageSubmissions(owner)).toEqual([]);
  const frozen = await freezeMessageSubmission(owner, request, scope, client);
  expect((await readComposerInputs(scope)).entries[0]?.state).toBe("submitting");
  expect((await readComposerDraft(scope)).content).toBe("新草稿");
  expect(frozen.request).toEqual(request);
  await expect(freezeMessageSubmission(owner, request, scope, client)).rejects.toThrow("消息操作身份已冻结");
  expect(await loadMessageSubmissions(owner)).toEqual([frozen]);
});

test("响应丢失按原身份查询并交接，不产生第二个POST", async () => {
  const record = await freezeMessageSubmission(owner, input());
  const methods: string[] = [];
  installSessionApiFetchMock(({ method, path }) => {
    methods.push(method);
    if (method === "POST") throw new TypeError("connection lost after acceptance");
    expect(path.endsWith(`/message-submissions/${encodeURIComponent(record.request.operation_id)}`)).toBe(true);
    return response({ session_id: owner.sessionId, thread_id: owner.threadId, operation_id: record.request.operation_id,
      status: "accepted", accepted: receipt(record.request.operation_id) });
  });
  const accepted = await submitFrozenMessage(PORT, record);
  expect(accepted).toEqual(receipt(record.request.operation_id));
  expect(methods).toEqual(["POST", "GET"]);
  expect(await loadMessageSubmissions(owner)).toEqual([]);
});

test.each(["after_execution_interrupt", "supplement"])(
  "旧冻结投递 %s 在刷新和手动重试时只查原回执，未知时完整保留", async strategy => {
    const { run: { delivery: _delivery, ...run }, ...request } = input();
    const old = { owner, createdAt: new Date().toISOString(), state: "unconfirmed",
      request: { ...request, run: { ...run, queue_dispatch_policy: strategy } } };
    await updateBrowserView(messageSubmissionKey(owner), () => [old]);
    const receiptPath = `/message-submissions/${encodeURIComponent(request.operation_id)}`;
    const methods: string[] = [];
    installSessionApiFetchMock(({ method, path }) => {
      methods.push(method);
      expect(method).toBe("GET");
      expect(path.endsWith(receiptPath)).toBe(true);
      return unknown(request.operation_id);
    });

    await reconcileMessageSubmissions(PORT, owner);
    const [reopened] = await loadMessageSubmissions(owner);
    await expect(submitFrozenMessage(PORT, reopened!)).rejects.toThrow("原提交的投递格式不可用");
    expect(await readBrowserView<(typeof old)[]>(messageSubmissionKey(owner))).toEqual([old]);
    expect(methods).toEqual(["GET", "GET"]);
  },
);

test.each([false, true])("旧普通发送先查询原操作，仅未知时用等价入参重试（已接收 %s）", async alreadyReceived => {
  const { run: { delivery: _delivery, ...run }, ...request } = input();
  const old = { owner, createdAt: new Date().toISOString(), state: "unconfirmed",
    request: { ...request, run: { ...run, queue_dispatch_policy: "after_execution" } } };
  await updateBrowserView(messageSubmissionKey(owner), () => [old]);
  const accepted: ComposerInputAccepted = { ...receipt(request.operation_id), delivery: "after_execution", disposition: "opened" };
  const methods: string[] = [];
  installSessionApiFetchMock(async ({ method, init }) => {
    methods.push(method);
    if (method === "GET") return alreadyReceived ? response({ session_id: owner.sessionId, thread_id: owner.threadId,
      operation_id: request.operation_id, status: "accepted", accepted }) : unknown(request.operation_id);
    expect(JSON.parse(String(init?.body))).toEqual({ ...request, run: { ...run, delivery: "after_execution" } });
    expect(await readBrowserView<(typeof old)[]>(messageSubmissionKey(owner))).toEqual([old]);
    return response(accepted);
  });
  const [reopened] = await loadMessageSubmissions(owner);
  await expect(submitFrozenMessage(PORT, reopened!)).resolves.toEqual(accepted);
  expect(methods).toEqual(alreadyReceived ? ["GET"] : ["GET", "POST"]);
  expect(await loadMessageSubmissions(owner)).toEqual([]);
});

test("编辑明确失败的旧冻结提交时保留原操作和附件", async () => {
  const { run: { delivery: _delivery, ...run }, ...request } = input();
  const old = { owner, createdAt: new Date().toISOString(), state: "rejected", error: "原拒绝回执",
    request: { ...request, run: { ...run, queue_dispatch_policy: "supplement" } } };
  await updateBrowserView(messageSubmissionKey(owner), () => [old]);
  const [reopened] = await loadMessageSubmissions(owner);
  await expect(resubmitRejectedMessage(reopened!, "后来编辑的内容")).rejects.toThrow("已保留原输入");
  expect(await readBrowserView<(typeof old)[]>(messageSubmissionKey(owner))).toEqual([old]);
});

test("冻结时清空原草稿，重新打开按前端身份确认提交且保留新草稿", async () => {
  const scope = `composer-list-${owner.threadId}`;
  const request = input();
  await writeComposerDraft(scope, request.message.content);
  const draft = await readComposerDraft(scope);
  await updateComposerInputs(scope, () => [{
    id: "front-A", operationId: request.operation_id, state: "editing", content: draft.content,
    draftRevision: draft.revision, attachments: [], skills: [],
  }]);
  const frozen = await freezeMessageSubmission(owner, request, scope);
  expect((await readComposerInputs(scope)).entries[0]?.state).toBe("submitting");
  expect((await readComposerDraft(scope)).content).toBe("");
  await writeComposerDraft(scope, "新写的默认草稿");
  installSessionApiFetchMock(({ method, path }) => {
    expect(method).toBe("GET");
    expect(path.endsWith(request.operation_id)).toBe(true);
    return response({ session_id: owner.sessionId, thread_id: owner.threadId, operation_id: request.operation_id,
      status: "accepted", accepted: receipt(request.operation_id) });
  });
  await reconcileMessageSubmissions(PORT, owner);
  expect(await loadMessageSubmissions(owner)).toEqual([frozen]);
  expect((await readComposerInputs(scope)).entries).toMatchObject([
    { id: "front-A", operationId: request.operation_id, state: "queued", messageId: "msg_canonical" },
  ]);
  await acceptMessageSubmission(frozen, receipt(request.operation_id), "observed");
  expect(await loadMessageSubmissions(owner)).toEqual([]);
  expect((await readComposerDraft(scope)).content).toBe("新写的默认草稿");
});

test("冻结后发送准入变化，原输入留在队列供重提且保留新草稿", async () => {
  const scope = `composer-list-${owner.threadId}`;
  const { operation_id: operationId } = input();
  await writeComposerDraft(scope, "A");
  const { revision } = await readComposerDraft(scope);
  await updateComposerInputs(scope, () => [{
    id: "front-A", operationId, state: "editing", content: "A", draftRevision: revision, attachments: [], skills: [],
  }]);
  let frozen = false;
  await expect(sendUserMessage(PORT, owner.sessionId, "A", undefined, [], owner.workspaceKey, "after_execution",
    owner.threadId, operationId, 4, [], () => {
      if (frozen) throw new Error("Thread 状态变化");
    }, scope, () => { frozen = true; })).rejects.toThrow("Thread 状态变化");
  expect((await readComposerDraft(scope)).content).toBe("");
  const [record] = await loadMessageSubmissions(owner);
  expect(record).toMatchObject({ request: { operation_id: operationId, message: { content: "A" } }, state: "rejected" });
  await writeComposerDraft(scope, "B");
  const retry = await resubmitRejectedMessage(record!, "A 已编辑", false, 5);
  expect(retry.request.selection_revision).toBe(5);
  expect(retry.request.operation_id).not.toBe(operationId);
  expect((await readComposerDraft(scope)).content).toBe("B");
});

test("重发历史 H 只提交留在 H 的附件，已取回的 A、B 和默认草稿 D 仍可继续编辑", async () => {
  const scope = `composer-list-${owner.threadId}`;
  const attachment = { file_id: "backyard://attachments/history/image.png", directory_uri: "backyard://attachments/history/",
    name: "image.png", content_type: "image/png" };
  const attachments = attachmentsFromMessage([attachment]);
  const operationId = `op_${crypto.randomUUID()}`;
  await writeComposerDraft(scope, "正在写的 D");
  await updateComposerInputs(scope, () => [
    { id: "front-A", state: "editing", content: "A", attachments: [], skills: [] },
    { id: "front-B", state: "editing", content: "B", attachments: [], skills: [] },
    { id: "front-H", state: "editing", content: "H", attachments, skills: [], operationId },
  ]);
  installSessionApiFetchMock(({ method, init }) => {
    expect(method).toBe("POST");
    const sent = JSON.parse(String(init?.body)) as MessageRunRequest;
    expect(sent.operation_id).toBe(operationId);
    expect(sent.message).toMatchObject({ content: "H", attachments: [attachment] });
    expect(sent.message.attachments).toHaveLength(1);
    return response(receipt(operationId));
  });
  await sendUserMessage(PORT, owner.sessionId, "H", "default", attachments.map(composerAttachmentInput),
    workspaceKey, "after_execution", owner.threadId, operationId, undefined, [], undefined, scope);
  expect((await readComposerDraft(scope)).content).toBe("正在写的 D");
  expect((await readComposerInputs(scope)).entries.map(entry => [entry.id, entry.state])).toEqual([
    ["front-A", "editing"], ["front-B", "editing"], ["front-H", "queued"],
  ]);
});

test("撤销观察后迟到的接收响应不释放尚未交接的输入", async () => {
  const record = await freezeMessageSubmission(owner, input());
  let release!: (value: Response) => void;
  let started!: () => void;
  const requested = new Promise<void>(resolve => { started = resolve; });
  installSessionApiFetchMock(() => {
    started();
    // 模拟 transport 忽略 abort；发布与输入交接仍须服从观察 owner。
    return new Promise<Response>(resolve => { release = resolve; });
  });
  const controller = new AbortController();
  const reconciled = reconcileMessageSubmissions(PORT, owner, controller.signal);
  await requested;
  controller.abort();
  release(response({ session_id: owner.sessionId, thread_id: owner.threadId,
    operation_id: record.request.operation_id, status: "accepted", accepted: receipt(record.request.operation_id) }));
  await expect(reconciled).rejects.toHaveProperty("name", "AbortError");
  expect(await loadMessageSubmissions(owner)).toEqual([record]);
});

test.each([409, 503])("HTTP %i不能确定拒绝，重新打开只查询且保留原输入", async status => {
  const record = await freezeMessageSubmission(owner, input());
  let posts = 0;
  installSessionApiFetchMock(({ method }) => {
    if (method === "POST") { posts += 1; return Response.json({ detail: "结果未知" }, { status }); }
    return unknown(record.request.operation_id);
  });
  await expect(submitFrozenMessage(PORT, record)).rejects.toBeInstanceOf(MessageSubmissionUnknownError);
  const reopened = await loadMessageSubmissions(owner);
  expect(reopened).toEqual([record]);
  await reconcileMessageSubmissions(PORT, owner);
  expect(posts).toBe(1);
  expect(await loadMessageSubmissions(owner)).toEqual([record]);
});

test("拒绝状态保存失败仍保留唯一冻结输入，不向Composer报告可回填的普通失败", async () => {
  const record = await freezeMessageSubmission(owner, input());
  const database = await openBrowserViewDatabase();
  const transaction = spyOn(database, "transaction").mockImplementation(() => { throw new DOMException("存储已满", "QuotaExceededError"); });
  installSessionApiFetchMock(({ method }) => method === "POST"
    ? Response.json({ detail: "输入不合法" }, { status: 422 }) : unknown(record.request.operation_id));
  try {
    await expect(submitFrozenMessage(PORT, record)).rejects.toBeInstanceOf(MessageSubmissionUnknownError);
  } finally { transaction.mockRestore(); }
  expect(await loadMessageSubmissions(owner)).toEqual([record]);
});

test("拒绝输入不在重启时发送；明确重提原子交接，丢弃不影响B及共享引用", async () => {
  const request = input();
  const plugin = { id: "plugin:v1:" + "a".repeat(64), name: "Chat" };
  request.message.skill_selection = { skill_refs: ["skill-entry:workspace:review"], plugin_refs: [plugin.id] };
  const draftKey = `submission-draft-${owner.threadId}`;
  await writeComposerDraft(draftKey, "草稿B");
  await updateComposerInputs(draftKey, () => [{ id: "front-A", state: "editing", content: request.message.content,
    operationId: request.operation_id, attachments: [], skills: [{ id: "skill-entry:workspace:review", name: "Review" }, plugin] }]);
  const record = await freezeMessageSubmission(owner, request, draftKey);
  const shared = await freezeMessageSubmission(owner, { ...request, operation_id: `op_${crypto.randomUUID()}` });
  let requests = 0;
  installSessionApiFetchMock(({ method }) => {
    requests += 1;
    return method === "POST" ? Response.json({ detail: "输入不合法" }, { status: 422 }) : unknown(request.operation_id);
  });
  await expect(submitFrozenMessage(PORT, record)).rejects.toBeInstanceOf(MessageSubmissionRejectedError);
  const rejected = (await loadMessageSubmissions(owner))[0]!;
  expect(rejected.state).toBe("rejected");
  // 另一操作也转为明确拒绝，仅为隔离恢复时不得发网络的断言。
  await rejectMessageSubmission(shared, "另一次输入拒绝");
  requests = 0;
  await reconcileMessageSubmissions(PORT, owner);
  expect(requests).toBe(0);
  const next = await resubmitRejectedMessage(rejected, "明确编辑后的A");
  expect(next.request.operation_id).not.toBe(request.operation_id);
  expect(next.request.message.attachments).toEqual(request.message.attachments);
  expect(next.request.message.skill_selection).toEqual(request.message.skill_selection);
  expect("run" in next.request && next.request.run).toEqual(request.run);
  expect((await loadMessageSubmissions(owner)).map(item => item.request.operation_id)).toEqual([next.request.operation_id, shared.request.operation_id]);
  expect((await readComposerInputs(draftKey)).entries).toMatchObject([{ id: "front-A", state: "submitting",
    content: "明确编辑后的A", operationId: next.request.operation_id,
    attachments: [{ file_id: "inline-a" }, { file_id: "inline-b" }],
    skills: [{ id: "skill-entry:workspace:review", name: "Review" }, plugin] }]);
  await releaseMessageSubmission(next);
  expect((await loadMessageSubmissions(owner))[0]!.request.message.attachments).toEqual(shared.request.message.attachments);
  const omitted = await resubmitRejectedMessage((await loadMessageSubmissions(owner))[0]!, "不带失效技能重新发送", true);
  expect(omitted.request.message.skill_selection).toBeUndefined();
  expect(omitted.request.message.attachments).toEqual(shared.request.message.attachments);
  expect((await readComposerDraft(draftKey)).content).toBe("草稿B");
});

test("原生文件输入只上传一次，结果未知后重试使用冻结引用", async () => {
  const operationId = `op_${crypto.randomUUID()}`;
  let transfers = 0, posts = 0;
  let transferId: string;
  const bodies: MessageRunRequest[] = [];
  installSessionApiFetchMock(({ path, method, init }) => {
    expect(path).not.toBe("/api/v1/workspace/files/raw");
    if (path === transferRoot + "/attachments/from-file") {
      transfers += 1;
      const body = JSON.parse(String(init?.body));
      expect(body.source).toBe("/target/native/a.txt");
      expect(body.name).toBe("a.txt");
      transferId = body.operation_id;
      return response({ state: "committed" });
    }
    if (path === `${transferRoot}/${transferId}`) {
      return response({ result: { file_id: "backyard://attachments/native/a.txt",
        directory_uri: "backyard://attachments/native/", name: "a.txt" } });
    }
    if (method === "POST") {
      posts += 1; bodies.push(JSON.parse(String(init?.body)) as MessageRunRequest);
      return posts === 1 ? Response.json({ detail: "结果未知" }, { status: 503 }) : response(receipt(operationId));
    }
    return unknown(operationId);
  });
  await expect(sendUserMessage(PORT, owner.sessionId, "输入", "default", [{ file_id: "/target/native/a.txt" }],
    workspaceKey, "after_execution", owner.threadId, operationId)).rejects.toBeInstanceOf(MessageSubmissionUnknownError);
  const record = (await loadMessageSubmissions(owner))[0]!;
  expect(record.request.message.attachments![0]).toEqual({ file_id: "backyard://attachments/native/a.txt",
    directory_uri: "backyard://attachments/native/", name: "a.txt" });
  await submitFrozenMessage(PORT, record);
  expect(transfers).toBe(1); expect(posts).toBe(2); expect(bodies[1]).toEqual(bodies[0]);
});

test("易失URL、重复身份和非拒绝输入改写均不会覆盖原记录", async () => {
  const request = input();
  const record = await freezeMessageSubmission(owner, request);
  request.message.content = "后来修改";
  expect((await loadMessageSubmissions(owner))[0]!.request.message.content).toBe("输入A");
  await expect(freezeMessageSubmission(owner, request)).rejects.toThrow("已冻结");
  await expect(resubmitRejectedMessage(record, "新内容")).rejects.toThrow("结果未知");
  await expect(freezeMessageSubmission(owner, { ...input(), message: { content: "", attachments: [{ file_id: "blob:temporary" }] } })).rejects.toThrow("临时页面");
  expect(await readBrowserView<unknown>(messageSubmissionKey(owner))).toEqual([record]);
});

test("回执属于另一Session或缺少队列水位时，不能释放唯一冻结输入", async () => {
  const record = await freezeMessageSubmission(owner, input());
  const accepted = receipt(record.request.operation_id);
  let invalid = { ...accepted, session_id: "ses_another" } as Partial<ComposerInputAccepted>;
  installSessionApiFetchMock(({ method }) => method === "POST" ? response(invalid) : unknown(record.request.operation_id));
  await expect(submitFrozenMessage(PORT, record)).rejects.toBeInstanceOf(MessageSubmissionUnknownError);
  expect(await loadMessageSubmissions(owner)).toEqual([record]);
  invalid = { ...accepted, revision: undefined };
  await expect(submitFrozenMessage(PORT, record)).rejects.toBeInstanceOf(MessageSubmissionUnknownError);
  expect(await loadMessageSubmissions(owner)).toEqual([record]);
});

test("开轮回执和控制快照先后互换都保留唯一正文，临时身份不能充当提交回执", async () => {
  const request = input();
  request.message.attachments = [];
  request.run.delivery = "after_execution";
  const row = submissionConversation(await freezeMessageSubmission(owner, request))!;
  const accepted: ComposerInputAccepted = { ...receipt(request.operation_id), disposition: "opened",
    delivery: "after_execution", execution_id: "execution", job_id: "job", turn_id: "turn" };
  const active = { ...row, jobId: "job", turnId: "turn", executionId: "execution",
    queueOperationId: request.operation_id, activeJobOverlay: true };
  expect(observedSubmissions([active], owner.sessionId, owner.threadId).size).toBe(0);
  for (const original of [row, active]) {
    const rows = acceptLocalTurn([original], accepted);
    expect(rows).toHaveLength(1);
    expect(localTurnInput(rows, request.operation_id, owner.sessionId, owner.threadId,
      "turn", "job", "execution")?.userMessage?.content).toBe(request.message.content);
    expect(localTurnInput(rows, request.operation_id, owner.sessionId, owner.threadId,
      "turn", "job", "other")).toBeUndefined();
    expect(observedSubmissions(rows, owner.sessionId, owner.threadId).get(request.operation_id)?.message_id)
      .toBe(accepted.message_id);
  }
  expect(hasLocalTurnText({ ...row, pendingSteering: true })).toBe(false);
  expect(hasLocalTurnText({ ...row, userMessage: { ...row.userMessage!, attachments: input().message.attachments ?? [] } })).toBe(false);
});

test("冻结普通输入与草稿交接同一事务完成，旧版本不覆盖新草稿", async () => {
  const scope = owner.threadId;
  await writeComposerDraft(scope, "刚刚编辑的新内容");
  const request = input();
  const submitted = {
    id: "submitted", operationId: request.operation_id, content: request.message.content,
    attachments: [], skills: [], state: "editing" as const, draftRevision: "old",
  };
  await expect(freezeMessageSubmission(owner, request, scope, { ...submitted, operationId: "op_other" }))
    .rejects.toThrow("输入与消息不一致");
  expect(await loadMessageSubmissions(owner)).toEqual([]);
  expect((await readComposerInputs(scope)).entries).toEqual([]);
  await freezeMessageSubmission(owner, request, scope, submitted);
  expect((await readComposerInputs(scope)).entries).toEqual([{ ...submitted, state: "submitting" }]);
  expect((await readComposerDraft(scope)).content).toBe("刚刚编辑的新内容");
  expect((await loadMessageSubmissions(owner))[0].request).toEqual(request);
});
