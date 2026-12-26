import "fake-indexeddb/auto";
import React from "react";
import { afterEach, expect, spyOn, test } from "bun:test";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { useComposerDraft, type ComposerDraftController } from "./useComposerDraft";
import { composerDraftScopeKey, readComposerDraft, updateComposerDraft, EMPTY_COMPOSER_DRAFT, type ComposerDefaultDraft } from "../../state/composerDrafts/storage";
import * as drafts from "../../state/composerDrafts/storage";
import { readBrowserView } from "../../state/browserViewStore";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import type { ComposerAttachment } from "../../state/composerDrafts/attachments";

async function writeComposerDraft(key: string | null, content: string): Promise<void> {
  await updateComposerDraft(key, draft => ({ ...draft, revision: crypto.randomUUID(), content }));
}

const workspaceKey = (workspaceId: string) => gatewayWorkspaceKey({ gatewayId: "gateway", workspaceId });
const renderers: ReactTestRenderer[] = [];
afterEach(() => { for (const renderer of renderers.splice(0)) act(() => renderer.unmount()); });
const flush = () => new Promise(resolve => setTimeout(resolve, 20));

async function mount(workspace: string, initialThread = "a") {
  const values = new Map<string, string>();
  const setters = new Map<string, React.Dispatch<React.SetStateAction<string>>>();
  const errors: string[] = [];
  function Draft({ thread }: { thread: string }) {
    const draft = useComposerDraft(composerDraftScopeKey(workspaceKey(workspace), "session", "gateway", thread), message => errors.push(message));
    const value = draft.value.content;
    const update: React.Dispatch<React.SetStateAction<string>> = action => {
      void draft.edit(current => ({ ...current, revision: crypto.randomUUID(),
        content: typeof action === "function" ? action(current.content) : action })).catch(() => {});
    };
    values.set(thread, value); setters.set(thread, update);
    return <span>{value}</span>;
  }
  let renderer!: ReactTestRenderer;
  await act(async () => { renderer = create(<Draft thread={initialThread} />); await flush(); });
  renderers.push(renderer);
  return { values, setters, errors, renderer, Draft };
}

test("未选择用户也保存草稿，两个 Thread 切换及重新挂载分别恢复", async () => {
  const m = await mount("thread-drafts");
  await act(async () => { m.setters.get("a")!("A 未发送"); await flush(); });
  await act(async () => { m.renderer.update(<m.Draft thread="b" />); await flush(); });
  expect(m.values.get("b")).toBe("");
  await act(async () => { m.setters.get("b")!("B 未发送"); await flush(); });
  await act(async () => { m.renderer.update(<m.Draft thread="a" />); await flush(); });
  expect(m.values.get("a")).toBe("A 未发送");
  const other = await mount("thread-drafts", "b");
  expect(other.values.get("b")).toBe("B 未发送");
  await writeComposerDraft(composerDraftScopeKey(workspaceKey("guest-draft"), "session", null), "无需登录");
  expect((await readComposerDraft(composerDraftScopeKey(workspaceKey("guest-draft"), "session", null))).content).toBe("无需登录");
});

test("恢复中的旧读取不能覆盖新输入，也不能跨 Thread 回填", async () => {
  let finish!: (value: ComposerDefaultDraft) => void;
  const reader = spyOn(drafts, "readComposerDraft").mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  try {
    const m = await mount("pending-draft");
    await act(async () => { m.setters.get("a")!("用户新输入"); finish({ ...EMPTY_COMPOSER_DRAFT, content: "旧值" }); await flush(); });
    expect(m.values.get("a")).toBe("用户新输入");
    expect(await readBrowserView(`draft:${composerDraftScopeKey(workspaceKey("pending-draft"), "session", "gateway", "a")}`)).toMatchObject({ content: "用户新输入" });
  } finally { reader.mockRestore(); }
});

test("超长输入保留在界面，明确报告未保存且不覆盖已有草稿", async () => {
  const key = composerDraftScopeKey(workspaceKey("overflow"), "session", "gateway", "a");
  await writeComposerDraft(key, "已保存原值");
  const m = await mount("overflow");
  await act(async () => { m.setters.get("a")!("x".repeat(100_001)); await flush(); });
  expect(m.values.get("a")?.length).toBe(100_001);
  expect(m.errors.join()).toContain("草稿尚未保存");
  expect((await readComposerDraft(key)).content).toBe("已保存原值");
});

test("存储错误不会伪装保存成功，当前输入继续可编辑", async () => {
  const writer = spyOn(drafts, "updateComposerDraft").mockRejectedValue(new Error("磁盘配额不足"));
  try {
    const m = await mount("quota");
    await act(async () => { m.setters.get("a")!("保留输入"); await flush(); });
    expect(m.values.get("a")).toBe("保留输入");
    expect(m.errors.join()).toContain("磁盘配额不足");
  } finally { writer.mockRestore(); }
});

test.each([undefined, "uploading"] as const)("未发送附件在卸载后恢复，已中断上传转为失败待重试（%s）", async uploadState => {
  const key = composerDraftScopeKey(workspaceKey("attachments"), "session", "gateway", "a");
  let value: ComposerAttachment[] = [], update!: React.Dispatch<React.SetStateAction<ComposerAttachment[]>>;
  function Attachments() {
    const draft = useComposerDraft(key, message => { throw new Error(message); });
    value = draft.value.attachments;
    update = action => { void draft.edit(current => ({ ...current, revision: crypto.randomUUID(),
      attachments: typeof action === "function" ? action(current.attachments) : action })); };
    return null;
  }
  let renderer!: ReactTestRenderer;
  await act(async () => { renderer = create(<Attachments />); await flush(); });
  const attachment: ComposerAttachment = { slotId: "draft-card", file_id: "file-draft", name: "图片.png",
    content_type: "image/png", data_url: "data:image/png;base64,AA==", mediaKind: "image", uploadState };
  await act(async () => { update([attachment]); await flush(); renderer.unmount(); });
  await act(async () => { renderer = create(<Attachments />); await flush(); });
  renderers.push(renderer);
  expect(value).toMatchObject([{ ...attachment, uploadState: uploadState === "uploading" ? "failed" : undefined }]);
  await act(async () => { update([]); await flush(); });
  expect(await readBrowserView(`draft:${key}`)).toBeUndefined();
});

test("切换 Thread 后，前一个 Thread 的在途读取不能显示在当前输入框", async () => {
  const pending = new Map<string, (value: ComposerDefaultDraft) => void>();
  const reader = spyOn(drafts, "readComposerDraft").mockImplementation(key => new Promise(resolve => { pending.set(key!, resolve); }));
  try {
    const m = await mount("switch-pending");
    await act(async () => { m.renderer.update(<m.Draft thread="b" />); await flush(); });
    await act(async () => { pending.get(composerDraftScopeKey(workspaceKey("switch-pending"), "session", "gateway", "a")!)!({ ...EMPTY_COMPOSER_DRAFT, content: "A 的迟到内容" }); await flush(); });
    expect(m.values.get("b")).toBe("");
    await act(async () => { pending.get(composerDraftScopeKey(workspaceKey("switch-pending"), "session", "gateway", "b")!)!({ ...EMPTY_COMPOSER_DRAFT, content: "B 的内容" }); await flush(); });
    expect(m.values.get("b")).toBe("B 的内容");
  } finally { reader.mockRestore(); }
});


test("外部附加沿原草稿writer保存最新输入，旧Thread句柄在切换及返回后仍失效", async () => {
  const values = new Map<string, string>(), controllers = new Map<string, ComposerDraftController | undefined>();
  const setters = new Map<string, React.Dispatch<React.SetStateAction<string>>>();
  function Draft({ thread }: { thread: string }) {
    const draft = useComposerDraft(composerDraftScopeKey(workspaceKey("external-draft"), "session", "gateway", thread), () => {});
    const value = draft.value.content;
    const update: React.Dispatch<React.SetStateAction<string>> = action => {
      void draft.edit(current => ({ ...current, revision: crypto.randomUUID(),
        content: typeof action === "function" ? action(current.content) : action })).catch(() => {});
    };
    const controller = draft.append ? { append: draft.append } : undefined;
    values.set(thread, value); setters.set(thread, update); controllers.set(thread, controller);
    return null;
  }
  let renderer!: ReactTestRenderer;
  await act(async () => { renderer = create(<Draft thread="a" />); await flush(); });
  renderers.push(renderer);
  const first = controllers.get("a")!;
  await act(async () => { setters.get("a")!("刚输入的正文"); await first.append("backyard://明确来源"); });
  expect(values.get("a")).toBe("刚输入的正文\nbackyard://明确来源");
  expect((await readComposerDraft(composerDraftScopeKey(workspaceKey("external-draft"), "session", "gateway", "a"))).content).toBe(values.get("a")!);
  await act(async () => { renderer.update(<Draft thread="b" />); await flush(); });
  await expect(first.append("不得改投B")).rejects.toThrow("接收草稿已关闭或改变");
  expect(values.get("b")).toBe("");
  await act(async () => { renderer.update(<Draft thread="a" />); await flush(); });
  await expect(first.append("旧句柄不得复活")).rejects.toThrow("接收草稿已关闭或改变");
  expect(values.get("a")).toBe("刚输入的正文\nbackyard://明确来源");
});

test("草稿恢复前不发布外部writer，附加写入失败保留输入并明确拒绝", async () => {
  let finish!: (value: ComposerDefaultDraft) => void;
  const reader = spyOn(drafts, "readComposerDraft").mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  let value = "", controller: ComposerDraftController | undefined;
  const errors: string[] = [];
  function Draft() {
    const draft = useComposerDraft(composerDraftScopeKey(workspaceKey("external-restore"), "session", "gateway", "a"), message => errors.push(message));
    value = draft.value.content;
    controller = draft.append ? { append: draft.append } : undefined;
    return null;
  }
  let renderer!: ReactTestRenderer;
  try {
    await act(async () => { renderer = create(<Draft />); await flush(); });
    renderers.push(renderer);
    expect(controller).toBeUndefined();
    await act(async () => { finish({ ...EMPTY_COMPOSER_DRAFT, content: "原有草稿" }); await flush(); });
    expect(controller).toBeDefined();
    const writer = spyOn(drafts, "updateComposerDraft").mockRejectedValue(new Error("存储配额不足"));
    try {
      await act(async () => { await expect(controller!.append("保留选定正文")).rejects.toThrow("存储配额不足"); });
      expect(value).toBe("原有草稿\n保留选定正文");
      expect(errors.join()).toContain("草稿尚未保存：存储配额不足");
    } finally { writer.mockRestore(); }
  } finally { reader.mockRestore(); }
});

test("开始配置只追加示例和精确来源 Skill，保留同名选择并按资源 ID 去重", async () => {
  const key = composerDraftScopeKey(workspaceKey("plugin-setup"), "session", "gateway", "a");
  const existing = { id: "workspace-skill", name: "setup" };
  const setup = { id: "plugin-skill", name: "setup" };
  await updateComposerDraft(key, draft => ({ ...draft, content: "原草稿", revision: crypto.randomUUID(), skills: [existing] }));
  let controller: ComposerDraftController | undefined;
  function Draft() {
    const draft = useComposerDraft(key, message => { throw new Error(message); });
    controller = draft.append ? { append: draft.append } : undefined;
    return null;
  }
  await act(async () => { renderers.push(create(<Draft />)); await flush(); });
  await act(async () => { await controller!.append("示例"); await controller!.append("配置", setup); await controller!.append("继续", setup); });
  expect(await readComposerDraft(key)).toMatchObject({ content: "原草稿\n示例\n配置\n继续", skills: [existing, setup] });
});
