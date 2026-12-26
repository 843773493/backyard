import "fake-indexeddb/auto";
import React from "react";
import { afterEach, expect, test } from "bun:test";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { flushComposerPersistence as flush } from "../../components/composer/composerTestFixtures";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { readBrowserView, updateBrowserView } from "../../state/browserViewStore";
import { composerDraftScopeKey, readComposerDraft, updateComposerDraft } from "../../state/composerDrafts/storage";
import { useComposerDraft, type ComposerDraftController } from "./useComposerDraft";

async function writeComposerDraft(key: string | null, content: string): Promise<void> {
  await updateComposerDraft(key, draft => ({ ...draft, revision: crypto.randomUUID(), content }));
}

let renderer: ReactTestRenderer | undefined;
afterEach(() => { if (renderer) act(() => renderer!.unmount()); renderer = undefined; });

test("未知格式恢复通过原 Hook 报错，不发布附加句柄，新输入不覆盖原件且其它 Thread 正常", async () => {
  const workspace = gatewayWorkspaceKey({ gatewayId: "gateway", workspaceId: "unreadable-hook" });
  const key = composerDraftScopeKey(workspace, "session", "gateway", "a")!;
  const original = { version: 2, text: "必须保留的旧草稿" };
  await writeComposerDraft(key, "原草稿");
  await updateBrowserView<unknown>(`draft:${key}`, () => original);
  const values = new Map<string, string>(), controllers = new Map<string, ComposerDraftController | undefined>();
  const setters = new Map<string, React.Dispatch<React.SetStateAction<string>>>(), errors: string[] = [];
  function Draft({ thread }: { thread: string }) {
    const draft = useComposerDraft(composerDraftScopeKey(workspace, "session", "gateway", thread), message => errors.push(message));
    const value = draft.value.content;
    const update: React.Dispatch<React.SetStateAction<string>> = action => {
      void draft.edit(current => ({ ...current, revision: crypto.randomUUID(),
        content: typeof action === "function" ? action(current.content) : action })).catch(() => {});
    };
    const controller = draft.append ? { append: draft.append } : undefined;
    values.set(thread, value); setters.set(thread, update); controllers.set(thread, controller);
    return <span>{value}</span>;
  }
  await act(async () => { renderer = create(<Draft thread="a" />); await flush(); });
  expect(values.get("a")).toBe("");
  expect(controllers.get("a")).toBeUndefined();
  expect(errors.join()).toContain("草稿格式无法识别");
  expect(await readBrowserView<typeof original>(`draft:${key}`)).toEqual(original);
  await act(async () => { setters.get("a")!("本次输入留在界面"); await flush(); });
  expect(values.get("a")).toBe("本次输入留在界面");
  expect(errors.join()).toContain("草稿尚未保存");
  expect(await readBrowserView<typeof original>(`draft:${key}`)).toEqual(original);
  await act(async () => { renderer!.update(<Draft thread="b" />); await flush(); });
  await act(async () => { setters.get("b")!("B 的正常草稿"); await flush(); });
  expect((await readComposerDraft(composerDraftScopeKey(workspace, "session", "gateway", "b"))).content).toBe("B 的正常草稿");
  expect(await readBrowserView<typeof original>(`draft:${key}`)).toEqual(original);
});

test("恢复后存储被换成未知格式时，原附加动作拒绝写入并保留该记录", async () => {
  const workspace = gatewayWorkspaceKey({ gatewayId: "gateway", workspaceId: "changed-draft-hook" });
  const key = composerDraftScopeKey(workspace, "session", "gateway", "a")!;
  await writeComposerDraft(key, "已恢复正文");
  let value = "", controller: ComposerDraftController | undefined;
  const errors: string[] = [];
  function Draft() {
    const draft = useComposerDraft(key, message => errors.push(message));
    value = draft.value.content;
    controller = draft.append ? { append: draft.append } : undefined;
    return <span>{value}</span>;
  }
  await act(async () => { renderer = create(<Draft />); await flush(); });
  expect(value).toBe("已恢复正文");
  expect(controller).toBeDefined();
  const original = { version: 3, text: "另一版本保留的正文" };
  await updateBrowserView<unknown>(`draft:${key}`, () => original);
  await act(async () => { await expect(controller!.append("新附加正文")).rejects.toThrow("草稿格式无法识别"); });
  expect(value).toBe("已恢复正文\n新附加正文");
  expect(errors.join()).toContain("草稿尚未保存");
  expect(await readBrowserView<typeof original>(`draft:${key}`)).toEqual(original);
});

test("正式消息已显示但草稿尚未清理时，新输入从空草稿开始", async () => {
  const key = "composer-draft-accepted-before-cleanup";
  await updateComposerDraft(key, draft => ({ ...draft, revision: "accepted", content: "已发送正文",
    attachments: [{ slotId: "image", file_id: "backyard://gateway/image", mediaKind: "image" }], caret: [2, 2] }));
  let current: ReturnType<typeof useComposerDraft>;
  function Draft() {
    current = useComposerDraft(key, message => { throw new Error(message); });
    return <span>{current.value.content}</span>;
  }
  await act(async () => { renderer = create(<Draft />); await flush(); });
  expect(current!.value.content).toBe("已发送正文");
  await act(async () => { await current!.append!("下一条草稿", undefined, "accepted"); });
  expect(await readComposerDraft(key)).toMatchObject({ content: "下一条草稿", attachments: [], skills: [] });
  expect((await readComposerDraft(key)).caret).toBeUndefined();
  await act(async () => { await current!.append!("补充", undefined, "accepted"); });
  expect((await readComposerDraft(key)).content).toBe("下一条草稿\n补充");
});
