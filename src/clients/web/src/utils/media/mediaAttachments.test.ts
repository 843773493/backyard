import { describe, expect, test } from "bun:test";
import { attachmentFilesFromClipboard, detectAttachmentMediaKind } from "./mediaAttachments";

function clipboard(text: string, files: File[] = []): DataTransfer {
  return { files, items: [], getData: (format: string) => format === "text/plain" ? text : "" } as unknown as DataTransfer;
}

describe("mediaAttachments", () => {
  test("把 PDF 等通用文件归入 file，不伪造图片或视频类型", () => {
    const pdf = new File(["%PDF-1.7"], "报告.pdf", {
      type: "application/pdf",
    });
    const unknown = new File(["plain text"], "说明.custom", {
      type: "application/octet-stream",
    });

    expect(detectAttachmentMediaKind(pdf)).toBe("file");
    expect(detectAttachmentMediaKind(unknown)).toBe("file");
  });

  test("仍然保留明确支持的视频扩展名识别", () => {
    const video = new File(["video"], "录屏.mkv", {
      type: "video/x-matroska",
    });

    expect(detectAttachmentMediaKind(video)).toBe("video");
  });

  test("按 MIME 前缀识别图片与视频，未知视频类型回退为 file", () => {
    const image = new File(["img"], "照片.png", { type: "image/png" });
    const mp4 = new File(["v"], "片段.mp4", { type: "video/mp4" });
    const unsupportedVideo = new File(["v"], "片段.avi", { type: "video/x-msvideo" });

    expect(detectAttachmentMediaKind(image)).toBe("image");
    expect(detectAttachmentMediaKind(mp4)).toBe("video");
    expect(detectAttachmentMediaKind(unsupportedVideo)).toBe("file");
  });

  test("缺少可用 MIME 时按视频扩展名回退识别", () => {
    const byExtension = new File(["v"], "录屏.mkv", { type: "" });

    expect(detectAttachmentMediaKind(byExtension)).toBe("video");
  });

  test("超过 1000 个 Unicode 码点才生成纯文本附件，并保留原始换行", async () => {
    const boundary = "😀".repeat(999) + "\r\n";
    expect(attachmentFilesFromClipboard(clipboard(boundary))).toEqual([]);

    const text = boundary + "中";
    const [attachment] = attachmentFilesFromClipboard(clipboard(text));
    expect(attachment?.name).toBe("pasted-text.txt");
    expect(attachment?.type.split(";")[0]).toBe("text/plain");
    expect(await attachment?.text()).toBe(text);
  });

  test("剪贴板有实际文件时继续发送原文件", () => {
    const image = new File(["image"], "截图.png", { type: "image/png" });
    expect(attachmentFilesFromClipboard(clipboard("中".repeat(1001), [image]))).toEqual([image]);
  });
});
