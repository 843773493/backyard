export type AttachmentMediaKind = "image" | "video" | "file";

// 与 Codex CLI 一致，按单次粘贴的 Unicode 码点计数。
const LARGE_PASTE_CHAR_THRESHOLD = 1000;

const VIDEO_EXTENSION_CONTENT_TYPES: Record<string, string> = {
  ".mp4": "video/mp4",
  ".webm": "video/webm",
  ".mov": "video/quicktime",
  ".mkv": "video/x-matroska",
};

const SUPPORTED_VIDEO_CONTENT_TYPES = new Set(
  Object.values(VIDEO_EXTENSION_CONTENT_TYPES),
);

function extensionFromName(name: string): string {
  const match = name.toLowerCase().match(/\.[^.]+$/);
  return match?.[0] ?? "";
}

function fallbackContentType(file: File, mediaKind: AttachmentMediaKind): string {
  if (file.type && mediaKind !== "video") {
    return file.type;
  }

  if (mediaKind === "video") {
    if (SUPPORTED_VIDEO_CONTENT_TYPES.has(file.type)) {
      return file.type;
    }

    const byExtension = VIDEO_EXTENSION_CONTENT_TYPES[extensionFromName(file.name)];
    if (byExtension) {
      return byExtension;
    }
  }

  if (mediaKind === "image") {
    return "image/png";
  }
  if (mediaKind === "video") {
    return "video/mp4";
  }
  return "application/octet-stream";
}

export function detectAttachmentMediaKind(file: File): AttachmentMediaKind {
  if (file.type.startsWith("image/")) {
    return "image";
  }
  if (file.type.startsWith("video/")) {
    if (SUPPORTED_VIDEO_CONTENT_TYPES.has(file.type)) {
      return "video";
    }

    const extension = extensionFromName(file.name);
    if (extension in VIDEO_EXTENSION_CONTENT_TYPES) {
      return "video";
    }

    return "file";
  }

  const extension = extensionFromName(file.name);
  if (extension in VIDEO_EXTENSION_CONTENT_TYPES) {
    return "video";
  }

  return "file";
}

function generatedAttachmentName(
  file: File,
  mediaKind: AttachmentMediaKind,
  contentType: string,
  index: number,
): string {
  if (file.name) {
    return file.name;
  }

  const filenameExtension = contentType === "application/octet-stream"
    ? "bin"
    : contentType.split("/")[1] || (mediaKind === "image" ? "png" : "mp4");
  const timestamp = new Date()
    .toISOString()
    .replace(/:/g, "")
    .replace(/\.\d{3}Z$/, "Z");
  return `clipboard-${mediaKind}-${timestamp}-${index + 1}.${filenameExtension}`;
}

export function describeAttachmentFile(file: File, fallbackIndex: number) {
  const mediaKind = detectAttachmentMediaKind(file);
  const contentType = fallbackContentType(file, mediaKind);
  const name = generatedAttachmentName(
    file,
    mediaKind,
    contentType,
    fallbackIndex,
  );
  return {
    name,
    content_type: contentType,
    mediaKind,
  };
}

export function attachmentFilesFromClipboard(data: DataTransfer): File[] {
  const filesFromFileList = Array.from(data.files);
  if (filesFromFileList.length > 0) {
    return filesFromFileList;
  }

  const filesFromItems: File[] = [];
  for (const item of Array.from(data.items)) {
    if (item.kind !== "file") continue;
    const file = item.getAsFile();
    if (file !== null) filesFromItems.push(file);
  }
  if (filesFromItems.length > 0) return filesFromItems;

  const text = data.getData("text/plain");
  let charCount = 0;
  for (const _character of text.replaceAll("\r\n", "\n")) {
    if (++charCount > LARGE_PASTE_CHAR_THRESHOLD) {
      return [new File([text], "pasted-text.txt", { type: "text/plain" })];
    }
  }
  return [];
}
