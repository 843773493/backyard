import { describe, expect, test } from "bun:test";
import React from "react";
import { act, create } from "react-test-renderer";
import MessageAttachments from "./MessageAttachments";
import { invalidateGatewayToken } from "../../../api/http";
import type { AttachmentRef, TurnAttachment } from "../../../types/backend";

const image: AttachmentRef = {
  file_id: "backyard://workspace/019d1b4a-1111-7000-8000-000000000001/resources/session/ses_fea5c0c71d0f76cc8844c3a8f90afede/attachments/att_4ee84a82b5e4c9e6651b13fd27dcf615",
  name: "image.png",
  content_type: "image/png",
  data_url: "data:image/png;base64,preview",
};

describe("MessageAttachments", () => {
  test("内联缩略图在正常刷新后保留，明确撤权后移除图片和失效的重试操作", () => {
    const port = 49329;
    let renderer!: ReturnType<typeof create>;
    act(() => { renderer = create(<MessageAttachments attachments={[image]} apiPort={port} sessionId="ses_test" />); });
    try {
      act(() => invalidateGatewayToken(port, "refresh"));
      expect(renderer.root.findByType("img").props.src).toBe(image.data_url);
      act(() => invalidateGatewayToken(port));
      expect(renderer.root.findAllByType("img")).toHaveLength(0);
      expect(renderer.root.findAllByProps({ className: "message-attachment-error" })).toHaveLength(0);
      expect(renderer.root.findByProps({ role: "status" }).children.join("")).toBeTruthy();
    } finally { act(() => renderer.unmount()); }
  });

  test("历史 owner 标记不可用的附件直接显示状态并禁用打开", () => {
    const attachment: TurnAttachment = { file_id: image.file_id, name: image.name, content_type: image.content_type, availability: "unavailable" };
    let renderer!: ReturnType<typeof create>;
    act(() => { renderer = create(<MessageAttachments attachments={[attachment]} apiPort={8014} sessionId="ses_test" onOpenAttachment={() => { throw new Error("不可用附件不得打开"); }} />); });
    expect(renderer.root.findByProps({ role: "status" }).children).toEqual(["附件不可用"]);
    expect(renderer.root.findByProps({ "data-availability": "unavailable" }).type).toBe("article");
    expect(renderer.root.findAllByType("button").every((button) => button.props.disabled)).toBe(true);
    act(() => renderer.unmount());
  });

  test("点击图片时打开悬浮预览，关闭后回到附件", () => {
    const opened: AttachmentRef[] = [];
    let renderer!: ReturnType<typeof create>;
    act(() => {
      renderer = create(
        <MessageAttachments
          attachments={[image]}
          apiPort={8014}
          sessionId="ses_test"
          onOpenAttachment={(attachment) => opened.push(attachment)}
        />,
      );
    });

    const button = renderer.root.findAllByProps({
      "aria-label": "预览 image.png",
    })[0];
    act(() => button.props.onClick());

    expect(opened).toEqual([]);
    expect(renderer.root.findByType("dialog").props["aria-label"]).toBe("预览 image.png");
    const close = renderer.root.findAllByType("button").find(button => button.props["aria-label"] === "关闭媒体查看器")!;
    act(() => close.props.onClick());
    expect(renderer.root.findAllByType("dialog")).toHaveLength(0);
    act(() => renderer.unmount());
  });

  test("PDF 显示文件类型图标，并保留右侧打开入口", () => {
    const file: AttachmentRef = {
      file_id: "backyard://workspace/019d1b4a-1111-7000-8000-000000000001/resources/attachments/att_6466e450a16b77b865c5829d6b6c56d9/original/content",
      directory_uri: "backyard://workspace/019d1b4a-1111-7000-8000-000000000001/resources/attachments/att_6466e450a16b77b865c5829d6b6c56d9",
      name: "report.pdf",
      content_type: "application/pdf",
    };
    const opened: AttachmentRef[] = [];
    let renderer!: ReturnType<typeof create>;
    act(() => {
      renderer = create(
        <MessageAttachments
          attachments={[file]}
          apiPort={8014}
          sessionId="ses_test"
          onOpenAttachment={(attachment) => opened.push(attachment)}
        />,
      );
    });

    const button = renderer.root.findAllByProps({
      "aria-label": "在右侧打开附件：report.pdf",
    })[0];
    expect(button.findByProps({
      className: "attachment-file-icon codicon codicon-file-pdf",
    }).props["aria-hidden"]).toBe("true");
    act(() => button.props.onClick());

    expect(opened).toEqual([file]);
    renderer.unmount();
  });
});
