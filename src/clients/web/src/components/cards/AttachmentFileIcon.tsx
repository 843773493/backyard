import type { MessageMediaKind } from "../../utils/media/messageMedia";

const attachmentFileIcons = new Map([
  ["pdf", "file-pdf"],
  ["txt", "file-text"], ["log", "file-text"], ["doc", "file-text"], ["docx", "file-text"],
  ["md", "markdown"], ["markdown", "markdown"],
  ["csv", "table"], ["tsv", "table"], ["xls", "table"], ["xlsx", "table"],
  ["zip", "file-zip"], ["tar", "file-zip"], ["gz", "file-zip"], ["7z", "file-zip"], ["rar", "file-zip"],
  ["json", "json"], ["xml", "file-code"], ["html", "file-code"], ["py", "file-code"], ["js", "file-code"], ["ts", "file-code"],
  ["mp3", "music"], ["wav", "music"], ["flac", "music"], ["m4a", "music"],
]);

export default function AttachmentFileIcon({ name, kind }: { name: string; kind: MessageMediaKind }) {
  const extension = /\.([^.]+)$/.exec(name)?.[1].toLowerCase() ?? "";
  const icon = attachmentFileIcons.get(extension) ?? (kind === "file" ? "file" : "file-media");
  return <span className={`attachment-file-icon codicon codicon-${icon}`} aria-hidden="true" />;
}
