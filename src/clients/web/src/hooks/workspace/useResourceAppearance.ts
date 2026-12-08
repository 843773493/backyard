import { useEffect, useRef, type RefObject } from 'react';
import type { ITheme } from '@xterm/xterm';
import { resourceAppearanceColors } from '../../../../../shared/resourceAppearance.js';
import type { AttachResourceKind } from '../../utils/attachUrls';

const palette = new WeakMap<Document, ITheme>();
const appearanceEvent = 'boxteam.resource.appearance';

/** 工作台把现有 xterm 配色随主题变更发布到当前文档。 */
export function publishResourceAppearance(document: Document, terminal: ITheme): void {
  palette.set(document, terminal);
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
    const document = node.ownerDocument;
    const host = document.defaultView;
    if (!host) return;
    const target = new URL(url, document.baseURI);
    const resourceId = target.searchParams.get(`${kind}Id`);
    let requestId: string;
    let documentId: string | undefined;
    let sentAppearance: string | undefined;
    const send = () => {
      if (!documentId || node !== frame.current) return;
      const style = host.getComputedStyle(node);
      const colors = Object.fromEntries(resourceAppearanceColors.map(role => [role, style.getPropertyValue(`--bt-${role}`).trim()]));
      const appearance = { colors, scheme: style.colorScheme,
        ...(kind === 'terminal' ? { terminal: palette.get(document) } : {}) };
      const signature = JSON.stringify(appearance);
      if (signature === sentAppearance) return;
      node.contentWindow?.postMessage({ type: `boxteam.${kind}.theme`, resourceId, documentId, ...appearance }, target.origin);
      sentAppearance = signature;
    };
    const receive = (event: MessageEvent<unknown>) => {
      if (event.source !== node.contentWindow || event.origin !== target.origin || node !== frame.current
        || !event.data || typeof event.data !== 'object') return;
      const message = event.data as { type?: string; resourceId?: string; documentId?: string; url?: string; requestId?: string };
      if (message.type !== `boxteam.${kind}.ready` || message.resourceId !== resourceId
        || message.url !== target.href || message.requestId !== requestId
        || typeof message.documentId !== 'string' || !message.documentId) return;
      if (documentId === message.documentId) return;
      documentId = message.documentId;
      send();
      readyCallback.current?.();
    };
    const request = () => {
      documentId = undefined;
      sentAppearance = undefined;
      requestId = Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-');
      node.contentWindow?.postMessage({ type: `boxteam.${kind}.appearance.request`, url: target.href, requestId }, target.origin);
    };
    host.addEventListener('message', receive);
    document.addEventListener(appearanceEvent, send);
    node.addEventListener('load', request);
    request();
    return () => {
      host.removeEventListener('message', receive);
      document.removeEventListener(appearanceEvent, send);
      node.removeEventListener('load', request);
    };
  }, [frame, url, kind, reload]);
}
