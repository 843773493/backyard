import { useEffect, useRef, type RefObject } from 'react';
import type { ITheme } from '@xterm/xterm';
import type { ISearchDecorationOptions } from '@xterm/addon-search';
import { resourceAppearanceColors } from '../../../../../shared/resourceAppearance.js';
import type { AttachResourceKind } from '../../utils/attachUrls';

interface TerminalResourceAppearance {
  terminal: ITheme;
  terminalSearch: ISearchDecorationOptions;
}

const palette = new WeakMap<Document, TerminalResourceAppearance>();
const appearanceEvent = 'backyard.resource.appearance';

/** 工作台把现有 xterm 配色随主题变更发布到当前文档。 */
export function publishResourceAppearance(document: Document, appearance: TerminalResourceAppearance): void {
  palette.set(document, appearance);
  document.dispatchEvent(new Event(appearanceEvent));
}

export function useResourceAppearance(
  frame: RefObject<HTMLIFrameElement>,
  url: string | null,
  kind: AttachResourceKind,
  onReady?: () => void,
  reload?: number,
): void {
  const readyCallback = useRef(onReady);
  readyCallback.current = onReady;
  useEffect(() => {
    if (!url) return;
    const node = frame.current;
    if (!node) return;
    return bindResourceAppearance(node, url, kind, () => readyCallback.current?.()).dispose;
  }, [frame, url, kind, reload]);
}

export function bindResourceAppearance(
  node: HTMLIFrameElement, url: string, kind: AttachResourceKind, onReady?: () => void,
): { refresh(): void; dispose(): void } {
  const document = node.ownerDocument;
  const host = document.defaultView;
  if (!host) throw new Error("资源 iframe 缺少宿主窗口");
  const target = new URL(url, document.baseURI);
  const resourceId = target.searchParams.get(`${kind}Id`);
  let requestId: string;
  let documentId: string | undefined;
  let sentAppearance: string | undefined;
  const send = () => {
    if (!documentId) return;
    const style = host.getComputedStyle(node);
    const colors = Object.fromEntries(resourceAppearanceColors.map(role => [role, style.getPropertyValue(`--bkyd-${role}`).trim()]));
    const appearance = { colors, scheme: style.colorScheme,
      ...(kind === 'terminal' ? palette.get(document) : {}) };
    const signature = JSON.stringify(appearance);
    if (signature === sentAppearance) return;
    node.contentWindow?.postMessage({ type: `backyard.${kind}.theme`, resourceId, documentId, ...appearance }, target.origin);
    sentAppearance = signature;
  };
  const receive = (event: MessageEvent<unknown>) => {
    if (event.source !== node.contentWindow || event.origin !== target.origin
      || !event.data || typeof event.data !== 'object') return;
    const message = event.data as { type?: string; resourceId?: string; documentId?: string; url?: string; requestId?: string };
    if (message.type !== `backyard.${kind}.ready` || message.resourceId !== resourceId
      || message.url !== target.href || message.requestId !== requestId
      || typeof message.documentId !== 'string' || !message.documentId) return;
    // 同一轮握手只绑定一次，重载时由 load 重新发起。
    if (documentId) return;
    documentId = message.documentId;
    send();
    onReady?.();
  };
  const request = () => {
    documentId = undefined;
    sentAppearance = undefined;
    requestId = Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-');
    node.contentWindow?.postMessage({ type: `backyard.${kind}.appearance.request`, url: target.href, requestId }, target.origin);
  };
  host.addEventListener('message', receive);
  document.addEventListener(appearanceEvent, send);
  node.addEventListener('load', request);
  request();
  return { refresh: send, dispose: () => {
    documentId = undefined;
    host.removeEventListener('message', receive);
    document.removeEventListener(appearanceEvent, send);
    node.removeEventListener('load', request);
  } };
}
