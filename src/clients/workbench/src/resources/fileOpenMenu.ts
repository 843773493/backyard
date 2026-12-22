import { Separator, toAction } from '../../upstream/src/vs/base/common/actions.js';
import { t } from '../../../shared/core/i18n/index.js';
import { IContextViewService, type IContextMenuService } from '../../upstream/src/vs/platform/contextview/browser/contextView.js';
import type { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import type { IEditorOptions } from '../../upstream/src/vs/platform/editor/common/editor.js';
import { IEditorService, ACTIVE_GROUP, SIDE_GROUP } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IEditorGroup, IEditorGroupsService } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { OpenWithEditorPicker } from '../../upstream/src/vs/workbench/services/editor/browser/openWithEditorPicker.js';
import { KeyCode, KeyMod } from '../../upstream/src/vs/base/common/keyCodes.js';
import { decodeKeybinding } from '../../upstream/src/vs/base/common/keybindings.js';
import { OS } from '../../upstream/src/vs/base/common/platform.js';
import { IKeybindingService } from '../../upstream/src/vs/platform/keybinding/common/keybinding.js';
import type { FileTreeMenuRequest } from '../../../web/src/components/workspace/fileTree/WorkspaceFileTreeContextMenu.js';
import { resourceFileRootUri } from '../../../web/src/utils/workspaceFileReferences.js';
import type { WorkspaceRouteOwner } from '../../../web/src/api/workspaceIdentity.js';
import { withWorkspaceFileConnection, workspaceFileUri } from '../workspace/workspaceFiles.js';
import { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { ATTACH_RESOURCE_URI, COPY_RESOURCE_URI } from './resourceActions.js';

/** 工作区文件操作和原生编辑器操作使用同一个 Workbench 菜单。 */
export function showFileTreeMenu(request: FileTreeMenuRequest, owner: WorkspaceRouteOwner,
  menus: IContextMenuService, editors: IEditorService, groups: IEditorGroupsService,
  instantiation: IInstantiationService, group: IEditorGroup): () => void {
  const { path, kind, anchor, source, onHide } = request;
  const editorActions = fileEditorActions(path, kind === 'directory', owner, editors, groups, instantiation, group);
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

function fileEditorActions(path: string, directory: boolean, owner: WorkspaceRouteOwner, editors: IEditorService, groups: IEditorGroupsService,
  instantiation: IInstantiationService, group: IEditorGroup) {
  const root = resourceFileRootUri(path);
  if (!root) throw new Error(t('workbench.fileMenu.rootMissing'));
  const resource = workspaceFileUri(owner, path, root);
  const open = (options: IEditorOptions, targetGroup = ACTIVE_GROUP) => {
    if (!groups.getGroup(group.id)) throw new Error(t('quickAccess.resource.invokingGroupClosed'));
    return editors.openEditor({ resource: withWorkspaceFileConnection(resource, owner.gatewayConnectionId), options: { ...options, sourceGroup: group.id } }, targetGroup);
  };
  const command = (id: string, label: string) => toAction({ id, label,
    run: () => instantiation.invokeFunction(accessor => accessor.get(ICommandService).executeCommand(id, resource)),
  });
  const copyLink = command(COPY_RESOURCE_URI, t('fileTree.menu.copyResourceLink'));
  if (directory) return [copyLink];
  return Separator.join([
    toAction({ id: 'backyard.file.open', label: t('workbench.fileMenu.open'), run: () => open({ pinned: true }) }),
    toAction({ id: 'backyard.file.preview', label: t('workbench.fileMenu.preview'), run: () => open({ pinned: false }) }),
    toAction({ id: 'backyard.file.openSide', label: t('workbench.fileMenu.openSide'), run: () => open({ pinned: true }, SIDE_GROUP) }),
    toAction({ id: 'backyard.file.openBelow', label: t('workbench.fileMenu.openBelow'),
      run: () => open({ pinned: true, sideBySideDirection: 'down' }, SIDE_GROUP) }),
    toAction({ id: 'backyard.file.openWith', label: t('workbench.fileMenu.openWith'), run: async () => {
      const options = await instantiation.createInstance(OpenWithEditorPicker).pick({ resource });
      if (options) await open({ ...options, pinned: true });
    } }),
  ], [
    copyLink,
    command(ATTACH_RESOURCE_URI, t('workbench.resource.attachToChat')),
  ]);
}
