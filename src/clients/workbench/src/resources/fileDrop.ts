import { registerInputDropTarget } from '../../upstream/src/vs/workbench/browser/dnd.js';
import { Extensions, type IDragAndDropContributionRegistry } from '../../upstream/src/vs/platform/dnd/browser/dnd.js';
import { Registry } from '../../upstream/src/vs/platform/registry/common/platform.js';
import { droppedTreeFiles, TREE_DRAG, TREE_FILES, treeDrag } from '../../../web/src/hooks/treeDrag.js';
import { workspaceRequestTargetFromKey, gatewayWorkspaceOwner } from '../../../web/src/api/workspaceIdentity.js';
import { resourceFileRootUri } from '../../../web/src/utils/workspaceFileReferences.js';
import { workspaceFileUri } from '../workspace/workspaceFiles.js';
import { t } from '../../../shared/core/i18n/index.js';

// 让原生落点决定目标组和分屏；仅承接同一窗口当前拖动的普通文件。
Registry.as<IDragAndDropContributionRegistry>(Extensions.DragAndDropContribution).register({
  dataFormatKey: TREE_FILES,
  setData() {},
  getEditorInputs(token) {
    const drag = droppedTreeFiles(token);
    if (!drag) return [];
    const target = workspaceRequestTargetFromKey(drag.workspaceId);
    const owner = { ...gatewayWorkspaceOwner(target), gatewayConnectionId: target.gateway_connection_id };
    return drag.resources.map(({ path }) => ({
      resource: workspaceFileUri(owner, path, resourceFileRootUri(path)!), options: { pinned: true },
    }));
  },
});

// 只穿过原生编辑器分组遮罩，菜单和模态框仍挡住下方落点。
function fileDropHit(element: HTMLElement, event: DragEvent): Element | undefined {
  if (!event.dataTransfer?.types.includes('Files') && !event.dataTransfer?.types.includes(TREE_DRAG)) return;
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

export function registerComposerDropTarget(container: HTMLElement, content: HTMLElement,
  currentDraft: () => { append(value: string): Promise<void> } | null | undefined, report: (cause: unknown) => void) {
  const input = (event: DragEvent) => {
    const hit = fileDropHit(content, event);
    return hit?.matches('textarea[data-accept-attachments]') ? hit : undefined;
  };
  const registration = registerInputDropTarget(container, {
    accepts: event => !!input(event),
    getHint: () => t('composer.attach'),
  });
  let previous: { element: Element; draft: ReturnType<typeof currentDraft>; token: string } | undefined;
  const receive = (event: DragEvent) => {
    const data = event.dataTransfer;
    if (!data?.types.includes(TREE_DRAG)) return;
    const element = input(event);
    const dropping = event.type === 'drop';
    const before = previous;
    previous = undefined;
    if (!element && !before) return;
    event.stopPropagation();
    event.preventDefault();
    const draft = currentDraft();
    const drag = treeDrag(content.ownerDocument, data, dropping);
    if (!dropping) {
      if (element && drag && draft) previous = { element, draft, token: drag.token };
      data.dropEffect = previous ? 'copy' : 'none';
    } else if (drag && draft && before && before.token === drag.token && before.element === element && before.draft === draft) {
      void draft.append(drag.resources.map(item => item.uri).join('\n')).catch(report);
    } else report(new Error(t('tree.changed')));
  };
  content.addEventListener('dragover', receive, true);
  content.addEventListener('drop', receive, true);
  return { dispose() {
    registration.dispose();
    content.removeEventListener('dragover', receive, true);
    content.removeEventListener('drop', receive, true);
  } };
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
