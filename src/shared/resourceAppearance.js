/** Terminal 和 Browser 附着文档共用的外观字段。 */
export const resourceAppearanceColors = [
  'reading-background', 'reading-foreground', 'text-muted', 'widget-border',
  'input-background', 'input-foreground', 'input-border', 'input-placeholder',
  'button-secondary-background', 'button-secondary-foreground', 'button-secondary-hover-background',
  'hover-background', 'hover-foreground', 'active-selection-background', 'active-selection-foreground',
  'menu-background', 'menu-foreground', 'menu-border', 'focus-border', 'toolbar-active-background', 'text-disabled',
  'link-foreground', 'status-danger', 'status-warning', 'status-success',
  'error-palette-background', 'error-palette-foreground',
];

/** 安装于具体文档。重载后生成新身份，只接受发给该文档的外观。 */
export function receiveResourceAppearance(kind, resourceId, apply) {
  if (window.parent === window || new URLSearchParams(location.search).get('embedded') !== '1') return () => {};
  const documentId = Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-');
  let ready = false;
  let requestId;
  const announce = () => {
    if (ready && requestId) window.parent.postMessage({
      type: `backyard.${kind}.ready`, resourceId, documentId, url: location.href, requestId,
    }, location.origin);
  };
  window.addEventListener('message', event => {
    // 扩展窗口的 DOM 由创建它的 Workbench 渲染，消息来源是同源 opener。
    if (event.origin !== location.origin || !event.source
      || (event.source !== window.parent && event.source !== window.parent.opener)) return;
    const message = event.data;
    if (message?.type === `backyard.${kind}.appearance.request` && message.url === location.href) {
      requestId = message.requestId;
      announce();
    }
    if (message?.type !== `backyard.${kind}.theme` || message.resourceId !== resourceId
      || message.documentId !== documentId) return;
    const root = document.documentElement;
    root.style.colorScheme = message.scheme;
    for (const role of resourceAppearanceColors) {
      const property = `--bkyd-${role}`;
      if (message.colors?.[role]) root.style.setProperty(property, message.colors[role]);
      else root.style.removeProperty(property);
    }
    apply?.(message.terminal, message.terminalSearch);
  });
  return () => { ready = true; announce(); };
}
