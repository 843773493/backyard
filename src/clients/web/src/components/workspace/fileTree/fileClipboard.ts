import { t } from "../../../../../shared/core/i18n/index.js";
import { workspaceOwnerFromKey } from "../../../api/workspaceIdentity";
import { decodeFileTreePath } from "../../../api";
import { copyTextToClipboard } from "../../../utils/clipboard";
import type { FileTreeContextMenuTarget } from "./useWorkspaceFileTreeContextMenu";

const formats = ["x-special/gnome-copied-files", "text/uri-list", "text/plain"];

// 同一窗口的两个文件树共享操作身份。只有本次系统读取匹配才能使用它。
let entry: { uri: string; label: string; location: ReturnType<typeof decodeFileTreePath>; workspaceId: string | null; cut?: string } | undefined;

export function matchFileClipboard(text: string, html: string) {
  if (entry?.uri !== text) entry = undefined;
  if (entry?.cut && !html.includes(entry.cut)) {
    throw new Error(t("fileTree.clipboard.cutExpired"));
  }
  return entry;
}

export function finishFileMove(cut: string) {
  if (entry?.cut === cut) entry = undefined;
}

export async function writeFileClipboard(target: FileTreeContextMenuTarget, workspaceId: string | null, move: boolean) {
  const uri = workspaceId && target.uri.startsWith("backyard://workspace/")
    && target.uri.includes("/resources/files/root/")
    ? `backyard://${workspaceOwnerFromKey(workspaceId).gatewayId}/${target.uri.slice("backyard://".length)}`
    : target.uri;
  const location = decodeFileTreePath(target.treePath);
  // 纯文本链接可被用户再次复制。只有同一次剪切写入的标记仍在时才允许移动。
  const cut = move ? crypto.randomUUID() : undefined;
  if (cut) {
    if (!navigator.clipboard?.write || typeof ClipboardItem === "undefined") throw new Error(t("fileTree.clipboard.cutUnavailable"));
    const span = document.createElement("span");
    span.id = cut;
    span.textContent = uri;
    await navigator.clipboard.write([new ClipboardItem({
      "text/plain": new Blob([uri], { type: "text/plain" }),
      "text/html": new Blob([span.outerHTML], { type: "text/html" }),
    })]);
  } else {
    await copyTextToClipboard(uri);
  }
  entry = { uri, label: target.label, location, workspaceId, cut };
}

// 粘贴事件的数据只能同步提取。右键操作同样只使用本次系统读取，不使用上次复制的文本。
export async function readFileClipboard(data?: DataTransfer | null) {
  if (data !== undefined) return { text: readFilePathTextFromClipboardData(data), html: data?.getData("text/html") ?? "" };
  if (navigator.clipboard?.read) {
    const items = await navigator.clipboard.read();
    for (const type of formats) {
      const item = items.find(candidate => candidate.types.includes(type));
      if (!item) continue;
      const text = (await (await item.getType(type)).text()).trim();
      if (text) return { text, html: item.types.includes("text/html") ? await (await item.getType("text/html")).text() : "" };
    }
  } else if (navigator.clipboard?.readText) {
    const text = (await navigator.clipboard.readText()).trim();
    if (text) return { text, html: "" };
  }
  throw new Error(t("fileTree.clipboard.pathUnavailable"));
}

export function readFilePathTextFromClipboardData(
  clipboardData: Pick<DataTransfer, "types" | "getData"> | null,
): string {
  if (!clipboardData) {
    throw new Error(t("fileTree.clipboard.pathUnavailable"));
  }
  for (const type of formats) {
    if (!Array.from(clipboardData.types).includes(type)) {
      continue;
    }
    const text = clipboardData.getData(type).trim();
    if (text) {
      return text;
    }
  }
  throw new Error(t("fileTree.clipboard.pathUnavailable"));
}
