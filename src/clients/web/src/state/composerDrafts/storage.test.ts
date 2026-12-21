import "fake-indexeddb/auto";
import { expect, test } from "bun:test";
import { workspaceRequestKey } from "../../api/workspaceIdentity";
import { readBrowserView, updateBrowserView } from "../browserViewStore";
import { acceptComposerInput, composerDraftScopeKey, composerInputsKey, EMPTY_COMPOSER_DRAFT, readComposerDraft,
  readComposerInputs, updateComposerDraft, updateComposerInputs, upsertComposerInput,
  type ComposerInputList } from "./storage";

async function writeComposerDraft(key: string | null, content: string): Promise<void> {
  await updateComposerDraft(key, draft => ({ ...draft, revision: crypto.randomUUID(), content }));
}

test("空记录、合法正文和明确清空继续使用同一草稿存储", async () => {
  const workspace = { gatewayId: "gateway", workspaceId: "valid-draft" };
  const key = composerDraftScopeKey(workspaceRequestKey({ ...workspace, gatewayConnectionId: "direct" }), "session", "gateway", "a")!;
  const relay = composerDraftScopeKey(workspaceRequestKey({ ...workspace, gatewayConnectionId: "relay" }), "session", "gateway", "a")!;
  expect((await readComposerDraft(null)).content).toBe("");
  expect((await readComposerDraft(key)).content).toBe("");
  await writeComposerDraft(key, "原生路径 /work/project 与资源 URI 都是用户正文");
  expect((await readComposerDraft(relay)).content).toBe("原生路径 /work/project 与资源 URI 都是用户正文");
  await writeComposerDraft(relay, "");
  expect(await readBrowserView(`draft:${key}`)).toBeUndefined();
});

test.each([
  { label: "null", value: null }, { label: "布尔值", value: false }, { label: "数字", value: 7 },
  { label: "数组", value: ["旧内容"] }, { label: "未知版本对象", value: { version: 2, text: "未来版本草稿" } },
])(
  "不可读草稿 $label 明确报错，后续写入或清空均保留原件", async ({ value: original }) => {
    const workspace = workspaceRequestKey({ gatewayId: "gateway", workspaceId: `unknown-draft-${JSON.stringify(original)}` });
    const key = composerDraftScopeKey(workspace, "session", "gateway", "a")!;
    await writeComposerDraft(key, "通过原 writer 创建的草稿");
    // 只在存储边界注入未知格式，不替换生产 reader／writer 或事务。
    await updateBrowserView<unknown>(`draft:${key}`, () => original);
    await expect(readComposerDraft(key)).rejects.toThrow("草稿格式无法识别");
    for (const next of ["不得覆盖原件", ""]) {
      await expect(writeComposerDraft(key, next)).rejects.toThrow("原记录");
      expect(await readBrowserView<typeof original>(`draft:${key}`)).toEqual(original);
    }
    const other = composerDraftScopeKey(workspace, "session", "gateway", "b")!;
    await writeComposerDraft(other, "其它 Thread 继续保存");
    expect((await readComposerDraft(other)).content).toBe("其它 Thread 继续保存");
  });

test("接纳只清理已发送的默认草稿版本，保留列表中的待编辑项和附件引用", async () => {
  const key = "composer-draft-accept-version";
  const attachment = { slotId: "image-1", file_id: "backyard://gateway/image", mediaKind: "image" as const };
  await updateComposerDraft(key, draft => ({
    ...draft, revision: "new-version", content: "等待回执期间的新文字", attachments: [attachment], caret: [2, 2],
  }));
  const pending = { id: "front-A", operationId: "op_1", content: "已提交正文", attachments: [],
    skills: [], state: "submitting" as const, draftRevision: "old-version" };
  await updateComposerInputs(key, () => [
    { ...pending, id: "front-B", operationId: "op_2", state: "editing", draftRevision: undefined, attachments: [attachment] },
    pending,
  ]);
  await acceptComposerInput(key, "op_1", "native-message-A", true);
  expect(await readComposerDraft(key)).toMatchObject({ revision: "new-version", content: "等待回执期间的新文字",
    attachments: [attachment], caret: [2, 2] });
  expect((await readComposerInputs(key)).entries).toMatchObject([
    { id: "front-B", state: "editing", attachments: [attachment] },
    { id: "front-A", state: "queued", messageId: "native-message-A" },
  ]);
  await updateComposerInputs(key, entries => upsertComposerInput(entries, {
    ...pending, id: "front-C", draftRevision: "new-version", operationId: "op_3",
  }));
  await acceptComposerInput(key, "op_3", "native-message-C", false);
  expect(await readComposerDraft(key)).toMatchObject({ content: "", attachments: [] });
  expect((await readComposerInputs(key)).entries.map(item => item.id)).toEqual(["front-B", "front-A", "front-C"]);
});

test("旧默认草稿一次性合并正文、附件和技能，清空后不会复活", async () => {
  const key = "legacy-composer-draft";
  await updateBrowserView(`draft:${key}`, () => "旧正文");
  const attachment = { file_id: "backyard://gateway/attachment", mediaKind: "file" };
  await updateBrowserView(`attachments:${key}`, () => [attachment]);
  await updateBrowserView(`draft-skills:${key}`, () => [{ id: "old-skill", name: "旧技能" }]);
  expect(await readComposerDraft(key)).toMatchObject({ content: "旧正文", attachments: [{ ...attachment, slotId: "draft:0" }],
    skills: [{ id: "old-skill", name: "旧技能" }] });
  await updateComposerDraft(key, () => EMPTY_COMPOSER_DRAFT);
  expect(await readBrowserView(`attachments:${key}`)).toBeUndefined();
  expect(await readBrowserView(`draft-skills:${key}`)).toBeUndefined();
  expect(await readComposerDraft(key)).toEqual(EMPTY_COMPOSER_DRAFT);
});

test("重复的前端 ID 留最后一项，同样正文的独立输入仍各自保留", async () => {
  const scope = "composer-input-id-deduplication";
  const key = composerInputsKey(scope);
  const entry = { id: "front-A", content: "同样的输入", state: "recent" as const, attachments: [], skills: [] };
  await updateBrowserView<ComposerInputList>(key, () => ({
    version: 1, selected: entry.id, entries: [
      { ...entry, content: "旧副本", operationId: "op_old" },
      { ...entry, id: "front-B", operationId: "op_B" },
      { ...entry, operationId: "op_A" },
    ],
  }));
  const { entries, selected } = await readComposerInputs(scope);
  expect(selected).toBe("front-A");
  expect(entries.map(item => [item.id, item.content, item.operationId])).toEqual([
    ["front-B", "同样的输入", "op_B"], ["front-A", "同样的输入", "op_A"],
  ]);
  expect((await readBrowserView<ComposerInputList>(key))?.entries).toHaveLength(2);
});
