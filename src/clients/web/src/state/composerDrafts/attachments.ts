import type { AttachmentRef } from "../../types/backend";
import { messageMediaKind, type MessageAttachment, type MessageMediaKind } from "../../utils/media/messageMedia";

export type ComposerAttachment = MessageAttachment & {
  slotId: string;
  mediaKind: MessageMediaKind;
  fromMessage?: true;
  uploadState?: "uploading" | "processing" | "paused" | "failed";
  transfer?: { resultKey: string; source?: File };
};

export function composerAttachmentInput(attachment: MessageAttachment): AttachmentRef {
  const { file_id, directory_uri, name, content_type, data_url } = attachment;
  return { file_id, directory_uri, name, content_type, ...(data_url ? { data_url } : {}) };
}

export function attachmentsFromMessage(attachments: readonly MessageAttachment[]): ComposerAttachment[] {
  return attachments.map((attachment, index) => {
    const { data_url: _preview, ...reference } = composerAttachmentInput(attachment);
    return { ...reference, slotId: `message:${index}`, availability: attachment.availability,
      mediaKind: messageMediaKind(attachment), fromMessage: true };
  });
}

export function restoreComposerAttachments(attachments: readonly (Omit<ComposerAttachment, "slotId"> & { slotId?: string })[]): ComposerAttachment[] {
  return attachments.map((attachment, index) => {
    const { slotId = `draft:${index}`, availability, mediaKind, fromMessage, transfer } = attachment;
    const uploadState = attachment.uploadState === "uploading" && !transfer ? "failed" : attachment.uploadState;
    // 草稿只保留业务引用和继续上传所需的原始输入。预览由当前页面重新取得。
    return { ...composerAttachmentInput(attachment), slotId, availability, mediaKind, fromMessage, transfer, uploadState };
  });
}
