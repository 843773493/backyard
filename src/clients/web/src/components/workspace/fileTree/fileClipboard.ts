import { t } from "../../../../../shared/core/i18n/index.js";
import { workspaceOwnerFromKey } from "../../../api/workspaceIdentity";
import { copyTextToClipboard } from "../../../utils/clipboard";
import type { FileSource } from "./useFileBatch";

const formats = ["x-special/gnome-copied-files", "text/uri-list", "text/plain"];
let entry: { text: string; sources: readonly FileSource[]; workspaceId: string | null; cut?: string } | undefined;
const listeners = new Set<() => void>();
function setClipboard(value: typeof entry) {
  entry = value;
  listeners.forEach(listener => listener());
}
export function observeFileClipboard(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}
export function currentCut() { return entry?.cut ? entry : undefined; }
export function cancelFileCut() {
  if (!currentCut()) return false;
  setClipboard(undefined);
  return true;
}

export function matchFileClipboard(text: string, html: string) {
  if (entry && entry.text !== text.replaceAll("\r\n", "\n")) setClipboard(undefined);
  const original = entry;
  if (original?.cut) {
    // 浏览器可包裹 HTML 片段，标记与整份有序文本必须属于同一个节点。一次读取即消费。
    setClipboard(undefined);
    const fragment = new DOMParser().parseFromString(html, "text/html").body;
    const marker = fragment.querySelector("span[id]");
    if (marker?.id !== original.cut || marker.textContent !== original.text || fragment.textContent?.trim() !== original.text) {
      throw new Error(t("fileTree.clipboard.cutExpired"));
    }
  }
  return original;
}

export function qualifyFileUri(uri: string, workspaceId: string | null) {
  return workspaceId && uri.startsWith("backyard://workspace/") && uri.includes("/resources/files/root/")
    ? `backyard://${workspaceOwnerFromKey(workspaceId).gatewayId}/${uri.slice("backyard://".length)}` : uri;
}

export async function writeFileClipboard(sources: readonly FileSource[], workspaceId: string | null, move: boolean) {
  const text = sources.map(source => qualifyFileUri(source.uri, workspaceId)).join("\n");
  const cut = move ? crypto.randomUUID() : undefined;
  if (cut) {
    if (!navigator.clipboard?.write || typeof ClipboardItem === "undefined") throw new Error(t("fileTree.clipboard.cutUnavailable"));
    const span = document.createElement("span");
    span.id = cut;
    span.textContent = text;
    await navigator.clipboard.write([new ClipboardItem({
      "text/plain": new Blob([text], { type: "text/plain" }),
      "text/html": new Blob([span.outerHTML], { type: "text/html" }),
    })]);
  } else {
    await copyTextToClipboard(text);
  }
  setClipboard({ text, sources, workspaceId, cut });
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
