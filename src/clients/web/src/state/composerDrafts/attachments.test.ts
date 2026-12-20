import { expect, test } from "bun:test";
import { attachmentsFromMessage, composerAttachmentInput, restoreComposerAttachments } from "./attachments";

const image = { file_id: "att_saved", directory_uri: "file:///workspace/attachments", name: "照片.png",
  content_type: "image/png" };

test("重复的消息附件各自占一张卡片，重发只投影资源引用", () => {
  const withPreview = { ...image, data_url: "data:image/png;base64,AA==" };
  const [first, second] = attachmentsFromMessage([withPreview, withPreview]);
  expect(first.slotId).not.toBe(second.slotId);
  expect(first.data_url).toBeUndefined();
  expect(first.fromMessage).toBe(true);
  expect(composerAttachmentInput(second)).toEqual(image);
  expect(restoreComposerAttachments([first, second]).map(item => item.slotId)).toEqual([first.slotId, second.slotId]);
});

test("恢复旧草稿保留待传原文件及重复引用，清除旧预览副本", () => {
  const uploaded = { ...image, mediaKind: "image" as const, previewBlob: new Blob(["原图"]), previewUrl: "blob:old" };
  const source = new File(["待上传"], "图片.png");
  const [first, second, inFlight] = restoreComposerAttachments([uploaded, uploaded, {
    ...image, mediaKind: "image", uploadState: "uploading", transfer: { resultKey: "result", source },
  }]);
  expect(first.slotId).not.toBe(second.slotId);
  expect(first).not.toHaveProperty("previewBlob");
  expect(first).not.toHaveProperty("previewUrl");
  expect(inFlight.transfer?.source).toBe(source);
});
