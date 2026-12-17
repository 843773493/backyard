import { t } from "../../../shared/core/i18n/index.js";
import { errorMessage } from "./errorMessage";
function fallbackCopyText(text: string): void {
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "true");
  textarea.style.position = "fixed";
  textarea.style.left = "-9999px";
  textarea.style.top = "0";
  document.body.appendChild(textarea);
  let active = document.activeElement;
  while (active?.shadowRoot?.activeElement) active = active.shadowRoot.activeElement;
  const focused = active instanceof HTMLElement ? active : null;
  const input = focused instanceof HTMLInputElement || focused instanceof HTMLTextAreaElement ? focused : null;
  const selection = input ? [input.selectionStart, input.selectionEnd, input.selectionDirection] as const : undefined;
  try {
    textarea.focus();
    textarea.select();
    // TODO: 兼容非安全上下文下 Clipboard API 不可用的浏览器，后续全站 HTTPS 后移除。
    if (!document.execCommand("copy")) throw new Error("浏览器拒绝复制文本");
  } finally {
    // 只还原仍由本次临时节点持有的焦点，用户已经切换时不抢回旧编辑器。
    const restore = document.activeElement === textarea;
    textarea.remove();
    if (restore && focused?.isConnected) {
      focused.focus({ preventScroll: true });
      if (input && selection) input.setSelectionRange(selection[0], selection[1], selection[2] ?? undefined);
    }
  }
}

export async function copyTextToClipboard(text: string): Promise<void> {
  let clipboardError: unknown = null;
  if (navigator.clipboard) {
    try {
      await navigator.clipboard.writeText(text);
      return;
    } catch (error) {
      clipboardError = error;
    }
  }

  try {
    fallbackCopyText(text);
  } catch (fallbackError) {
    if (clipboardError) {
      const clipboardMessage = errorMessage(clipboardError);
      const fallbackMessage = errorMessage(fallbackError);
      throw new Error(
        `Clipboard API 失败：${clipboardMessage}；兼容复制失败：${fallbackMessage}`,
      );
    }
    throw fallbackError;
  }
}

/**
 * 在用户点击仍然有效时启动剪贴板写入，内容本身可以异步生成。
 * 浏览器会在 ClipboardItem 内部等待文本 Promise，避免网络请求结束后
 * 才调用 Clipboard API 导致用户手势失效。
 */
export async function copyTextToClipboardFromPromise(
  textPromise: Promise<string>,
): Promise<void> {
  if (navigator.clipboard?.write && typeof ClipboardItem !== "undefined") {
    const blobPromise = textPromise.then(text => new Blob([text], { type: "text/plain" }));
    try {
      const item = new ClipboardItem({ "text/plain": blobPromise });
      await navigator.clipboard.write([item]);
      return;
    } catch (clipboardError) {
      const text = await textPromise;
      try {
        fallbackCopyText(text);
        return;
      } catch (fallbackError) {
        const clipboardMessage = errorMessage(clipboardError);
        const fallbackMessage = errorMessage(fallbackError);
        throw new Error(
          `Clipboard API 失败：${clipboardMessage}；兼容复制失败：${fallbackMessage}`,
        );
      }
    }
  }

  await copyTextToClipboard(await textPromise);
}

export async function readTextFromClipboard(): Promise<string> {
  if (!navigator.clipboard?.readText) throw new Error(t("clipboard.readUnavailable"));
  const text = (await navigator.clipboard.readText()).trim();
  if (!text) throw new Error(t("clipboard.empty"));
  return text;
}
