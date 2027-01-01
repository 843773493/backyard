import { Separator, toAction } from '../../upstream/src/vs/base/common/actions.js';
import { t } from '../../../shared/core/i18n/index.js';
import { IContextViewService, type IContextMenuService } from '../../upstream/src/vs/platform/contextview/browser/contextView.js';
import type { IInstantiationService, ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import type { IEditorOptions } from '../../upstream/src/vs/platform/editor/common/editor.js';
import { IEditorService, ACTIVE_GROUP, SIDE_GROUP } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IEditorGroup, IEditorGroupsService } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { OpenWithEditorPicker } from '../../upstream/src/vs/workbench/services/editor/browser/openWithEditorPicker.js';
import { KeyCode, KeyMod } from '../../upstream/src/vs/base/common/keyCodes.js';
import { decodeKeybinding } from '../../upstream/src/vs/base/common/keybindings.js';
import { OS } from '../../upstream/src/vs/base/common/platform.js';
import { IKeybindingService } from '../../upstream/src/vs/platform/keybinding/common/keybinding.js';
import type { FileTreeMenuRequest } from '../../../web/src/components/workspace/fileTree/WorkspaceFileTreeContextMenu.js';
import { Codicon } from '../../upstream/src/vs/base/common/codicons.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { Action2, MenuId, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { ContextKeyExpr } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { isEditorCommandsContext } from '../../upstream/src/vs/workbench/common/editor.js';
import actionTitles from '../../../shared/core/i18n/actionTitles.en.json';
import { HtmlPreviewInput } from './htmlPreview.js';
import { isHtmlFileReference, resourceFileRootUri } from '../../../web/src/utils/workspaceFileReferences.js';
import { previewWorkspaceFilePlacements } from '../../../web/src/api/workspaceFilesystem.js';
import { parentFileTreePath } from '../../../web/src/components/workspace/fileTree/workspaceFileTreePaths.js';
import { workspaceRequestKey, type WorkspaceRouteOwner } from '../../../web/src/api/workspaceIdentity.js';
import { workspaceFileUri } from '../workspace/workspaceFiles.js';
import { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import type { ComposerResourceTarget } from '../sessions/composerActions.js';
import { ATTACH_RESOURCE_URI, COPY_RESOURCE_URI } from './resourceActions.js';

const htmlActions = [
  { id: 'backyard.file.openHtml', key: 'workspace.preview.html.open', side: false, icon: Codicon.preview },
  { id: 'backyard.file.openHtmlSide', key: 'workspace.preview.html.openSide', side: true, icon: Codicon.openPreview },
] as const;
const htmlFile = ContextKeyExpr.and(ContextKeyExpr.equals('resourceScheme', 'backyard-file'), ContextKeyExpr.regex('resourceExtname', /^\.html?$/i));

for (const { id, key, side, icon } of htmlActions) {
  registerAction2(class extends Action2 {
    constructor() {
      const order = side ? 2 : 1;
      super({ id, title: { value: t(key), original: actionTitles[key] }, icon, f1: true, precondition: htmlFile,
        menu: [
          { id: MenuId.EditorTitle, group: 'navigation', order, when: htmlFile },
          { id: MenuId.EditorTitleContext, group: '1_html_preview', order, when: htmlFile },
          { id: MenuId.EditorContext, group: '1_html_preview', order, when: htmlFile },
        ] });
    }
    run(accessor: ServicesAccessor, supplied?: URI, context?: unknown) {
      const editors = accessor.get(IEditorService);
      const groups = accessor.get(IEditorGroupsService);
      const sourceGroup = isEditorCommandsContext(context) ? context.groupId : groups.activeGroup.id;
      const group = groups.getGroup(sourceGroup);
      if (!group) throw new Error(t('quickAccess.resource.invokingGroupClosed'));
      const file = URI.isUri(supplied) ? supplied : group.activeEditor?.resource;
      if (!file) throw new Error(t('workbench.resource.referenceTargetMissing'));
      return editors.openEditor(new HtmlPreviewInput(file), { pinned: true, sourceGroup }, side ? SIDE_GROUP : ACTIVE_GROUP);
    }
  });
}

/** 工作区文件操作和原生编辑器操作使用同一个 Workbench 菜单。 */
export function showFileTreeMenu(request: FileTreeMenuRequest, owner: WorkspaceRouteOwner,
  menus: IContextMenuService, editors: IEditorService, groups: IEditorGroupsService,
  instantiation: IInstantiationService, group: IEditorGroup, recipient: ComposerResourceTarget | null = null): () => void {
  const { path, kind, anchor, source, onHide } = request;
  const sources = request.sources ?? [{ uri: path, kind }];
  const resources = sources.map(item => workspaceFileUri(owner, item.uri, resourceFileRootUri(item.uri)!));
  const check = () => {
    request.check?.();
    if (!groups.getGroup(group.id)) throw new Error(t('quickAccess.resource.invokingGroupClosed'));
  };
  const editorActions = sources.length === 1
    ? fileEditorActions(path, kind === 'directory', owner, editors, instantiation, group, check) : [];
  editorActions.push(
    toAction({ id: COPY_RESOURCE_URI, label: t('fileTree.menu.copyResourceLink'),
      run: () => instantiation.invokeFunction(accessor => accessor.get(ICommandService).executeCommand(COPY_RESOURCE_URI, resources)) }),
    toAction({ id: ATTACH_RESOURCE_URI, label: t('workbench.resource.attachToChat'), run: () => {
      return instantiation.invokeFunction(accessor => accessor.get(ICommandService)
        .executeCommand(ATTACH_RESOURCE_URI, resources, undefined, recipient, check));
    } }),
  );
  if (sources.every(item => item.kind === 'file')) {
    editorActions.push(...comparisonActions(owner, sources.map(item => item.uri), editors, group, check));
  }
  const fileActions = request.groups.map(items => items.map(action => toAction({
    ...action, id: `backyard.fileTree.${action.id}`,
  })));
  const actions = Separator.join(editorActions, ...fileActions);
  let visible = true;
  source.focus({ preventScroll: true });
  menus.showContextMenu({
    getAnchor: () => anchor,
    autoSelectItem: anchor === source,
    getMenuClassName: () => 'backyard-file-tree-menu',
    getActions: () => actions,
    getKeyBinding: ({ id }) => instantiation.invokeFunction(accessor => {
      const service = accessor.get(IKeybindingService);
      const key = id === 'backyard.fileTree.copy' ? KeyCode.KeyC : id === 'backyard.fileTree.cut' ? KeyCode.KeyX : id === 'backyard.fileTree.paste' ? KeyCode.KeyV : undefined;
      return key === undefined ? service.lookupKeybinding(id) : service.resolveKeybinding(decodeKeybinding(KeyMod.CtrlCmd | key, OS)!)[0];
    }),
    onHide: () => {
      visible = false;
      onHide();
    },
  });
  return () => {
    if (visible) instantiation.invokeFunction(accessor => accessor.get(IContextViewService).hideContextView(true));
  };
}

type ComparisonFile = { owner: WorkspaceRouteOwner; path: string; version?: string };
let comparison: ComparisonFile | undefined;

async function checkComparison({ owner, path, version }: ComparisonFile) {
  const [result] = await previewWorkspaceFilePlacements(0, workspaceRequestKey(owner), [{
    source_path: path, directory_path: parentFileTreePath(path), name: decodeURIComponent(path.split('/').at(-1)!),
    kind: 'copy', expected_source_version: version,
  }]);
  return result.source_version;
}

function comparisonActions(owner: WorkspaceRouteOwner, paths: string[], editors: IEditorService, group: IEditorGroup, check?: () => void) {
  const compare = async (left: ComparisonFile, right: ComparisonFile) => {
    check?.();
    await Promise.all([checkComparison(left), checkComparison(right)]);
    check?.();
    const input = (item: ComparisonFile) => ({ resource: workspaceFileUri(item.owner, item.path, resourceFileRootUri(item.path)!) });
    await editors.openEditor({ original: input(left), modified: input(right), options: { pinned: true } }, group);
  };
  const current = { owner, path: paths[0] };
  if (paths.length === 2) return [toAction({ id: 'backyard.files.compare', label: t('tree.compare'),
    run: () => compare(current, { owner, path: paths[1] }) })];
  if (paths.length !== 1) return [];
  const left = comparison;
  return [toAction({ id: 'backyard.files.selectForCompare', label: t('tree.compareSelect'), run: async () => {
    check?.();
    const version = await checkComparison(current);
    check?.();
    comparison = { ...current, version };
  } }), ...(left ? [toAction({ id: 'backyard.files.compareWith', label: t('tree.compareWith'), run: () => compare(left, current) })] : [])];
}

function fileEditorActions(path: string, directory: boolean, owner: WorkspaceRouteOwner, editors: IEditorService,
  instantiation: IInstantiationService, group: IEditorGroup, check: () => void) {
  const root = resourceFileRootUri(path);
  if (!root) throw new Error(t('workbench.fileMenu.rootMissing'));
  const resource = workspaceFileUri(owner, path, root);
  const open = (options: IEditorOptions, targetGroup = ACTIVE_GROUP) => {
    check();
    return editors.openEditor({ resource, options: { ...options, sourceGroup: group.id } }, targetGroup);
  };
  const invoke = (id: string, ...args: unknown[]) => {
    check();
    return instantiation.invokeFunction(accessor => accessor.get(ICommandService).executeCommand(id, ...args));
  };
  if (directory) return [
    toAction({ id: 'backyard.files.searchFolder', label: t('tree.searchFolder'), run: () => invoke('search.action.openNewEditor', {
        query: '', triggerSearch: false, scope: { version: 1, kind: 'workspace', workspaces: [{
          ...owner, rootUri: root, folderUri: path === root ? undefined : path, label: decodeURIComponent(path.split('/').at(-1)!),
        }] },
      }) }),
    toAction({ id: 'backyard.files.terminal', label: t('tree.terminal'),
      run: () => invoke('backyard.terminal.newInActiveWorkspace', { owner, uri: path }) }),
  ];
  return [
    ...(isHtmlFileReference(path) ? htmlActions.map(({ id, key }) => toAction({
      id, label: t(key), run: () => invoke(id, resource, { groupId: group.id }),
    })) : []),
    toAction({ id: 'backyard.file.open', label: t('workbench.fileMenu.open'), run: () => open({ pinned: true }) }),
    toAction({ id: 'backyard.file.preview', label: t('workbench.fileMenu.preview'), run: () => open({ pinned: false }) }),
    toAction({ id: 'backyard.file.openSide', label: t('workbench.fileMenu.openSide'), run: () => open({ pinned: true }, SIDE_GROUP) }),
    toAction({ id: 'backyard.file.openBelow', label: t('workbench.fileMenu.openBelow'),
      run: () => open({ pinned: true, sideBySideDirection: 'down' }, SIDE_GROUP) }),
    toAction({ id: 'backyard.file.openWith', label: t('workbench.fileMenu.openWith'), run: async () => {
      const options = await instantiation.createInstance(OpenWithEditorPicker).pick({ resource });
      if (options) await open({ ...options, pinned: true });
    } }),
  ];
}
