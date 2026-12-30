import { registerInputDropTarget } from '../../upstream/src/vs/workbench/browser/dnd.js';
import { t } from '../../../shared/core/i18n/index.js';

// 只穿过原生编辑器分组遮罩，菜单和模态框仍挡住下方落点。
function fileDropHit(element: HTMLElement, event: DragEvent): Element | undefined {
  if (!event.dataTransfer?.types.includes('Files')) return;
  const { clientX, clientY } = event;
  const front = (root: Document | ShadowRoot) => root.elementsFromPoint(clientX, clientY)
    .find(item => !item.closest('#monaco-workbench-editor-drop-overlay'));
  let hit = front(element.ownerDocument);
  while (hit?.shadowRoot) {
    const child = front(hit.shadowRoot);
    if (!child || child.getRootNode() !== hit.shadowRoot) return;
    hit = child;
  }
  return hit && element.contains(hit) ? hit : undefined;
}

export function registerComposerDropTarget(container: HTMLElement, content: HTMLElement) {
  return registerInputDropTarget(container, {
    accepts: event => !!fileDropHit(content, event)?.matches('textarea[data-accept-attachments]'),
    getHint: () => t('composer.attach'),
  });
}

export function registerFileDropTarget(element: HTMLElement, accepts: (hit: Element) => boolean): () => void {
  // Code OSS 用 contains 检查编辑器分组，React 的文件树在独立的 ShadowRoot 内。
  const root = element.getRootNode();
  const target = 'host' in root ? (root as ShadowRoot).host as HTMLElement : element;
  const registration = registerInputDropTarget(target, {
    accepts(event) {
      const hit = fileDropHit(element, event);
      return !!hit && accepts(hit);
    },
    getHint: () => t('fileTree.transfer.direction.upload'),
  });
  return () => registration.dispose();
}
