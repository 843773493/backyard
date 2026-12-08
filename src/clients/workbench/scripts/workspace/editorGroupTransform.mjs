import { join } from 'node:path';

export const editorGroupSourcePaths = [
  'src/vs/platform/editor/common/editor.ts',
  'src/vs/workbench/services/editor/common/editorGroupFinder.ts',
  'src/vs/workbench/browser/parts/editor/editorDropTarget.ts',
  'src/vs/workbench/browser/parts/editor/modalEditorPart.ts',
];

/** 编辑器组沿原生选组、拖放和浮层焦点规则。 */
export function transformEditorGroups(root, path, source, replaceOnce) {
  if (path === join(root, 'upstream', editorGroupSourcePaths[0])) {
    return replaceOnce(source, 'export interface IEditorOptions {', `export interface IEditorOptions {
  /** 普通打开和侧开的发起组，不是强制目标；不传时沿原活动组规则。 */
  sourceGroup?: number;
  /** 单次侧开的方向；未指定时使用原工作台设置。 */
  sideBySideDirection?: 'right' | 'down';`);
  }
  if (path === join(root, 'upstream', editorGroupSourcePaths[1])) {
    let contents = "import { localize } from '../../../../nls.js';\n" + source;
    contents = replaceOnce(contents, 'IEditorGroup, GroupsOrder,', 'IEditorGroup, GroupDirection, GroupsOrder,');
    contents = replaceOnce(contents, 'const options = input.options;', `const options = input.options;
  const sourceGroup = options?.sourceGroup === undefined ? editorGroupService.activeGroup : editorGroupService.getGroup(options.sourceGroup);
  if (!sourceGroup) throw new Error(localize('editorSourceGroupClosed', "The editor group that initiated this action has been closed."));`);
    contents = replaceOnce(contents, 'const direction = preferredSideBySideGroupDirection(configurationService);',
      "const direction = options?.sideBySideDirection === undefined ? preferredSideBySideGroupDirection(configurationService) : options.sideBySideDirection === 'down' ? GroupDirection.DOWN : GroupDirection.RIGHT;");
    contents = replaceOnce(contents, 'editorGroupService.findGroup({ direction })', 'editorGroupService.findGroup({ direction }, sourceGroup)');
    contents = replaceOnce(contents, 'editorGroupService.addGroup(editorGroupService.activeGroup, direction)', 'editorGroupService.addGroup(sourceGroup, direction)');
    return replaceOnce(contents, 'let candidateGroup = editorGroupService.activeGroup;', 'let candidateGroup = sourceGroup;');
  }
  if (path === join(root, 'upstream', editorGroupSourcePaths[2])) {
    let contents = replaceOnce(source, 'extractTreeDropData, ResourcesDropHandler', 'extractTreeDropData, isInputDropTarget, ResourcesDropHandler');
    contents = replaceOnce(contents, 'this.counter++;\n', `this.counter++;

    if (containsDragType(event, DataTransfers.FILES) && isInputDropTarget(event.target as HTMLElement, event)) {
      this.disposeOverlay();
      this.updateContainer(false);
      return;
    }
`);
    return replaceOnce(contents, 'onDragOver: e => {', `onDragOver: e => {
        // 从编辑器拖到文件树时，移开已经覆盖文件树的原生放置层。
        if (containsDragType(e, DataTransfers.FILES) && isInputDropTarget(this.groupView.element, e)) {
          this.dispose();
          return;
        }`);
  }
  if (path === join(root, 'upstream', editorGroupSourcePaths[3])) {
    const capture = `// Capture close keybindings before focused controls can stop propagation.
		disposables.add(addDisposableListener(modalElement, EventType.KEY_DOWN, e => {
			const event = new StandardKeyboardEvent(e);`;
    return replaceOnce(source, capture, `${capture}
			// 内层菜单和原生模态框先处理 Escape；composedPath 同时覆盖 Shadow DOM。
			if (event.equals(KeyCode.Escape) && e.composedPath().some(node => isHTMLElement(node) && node.matches('[role="menu"], dialog[open]'))) {
				return;
			}`);
  }
  return source;
}
