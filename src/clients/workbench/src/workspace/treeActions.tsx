import { getActiveElement } from '../../upstream/src/vs/base/browser/dom.js';
import { toAction } from '../../upstream/src/vs/base/common/actions.js';
import { EditorContextKeys } from '../../upstream/src/vs/editor/common/editorContextKeys.js';
import { UndoCommand } from '../../upstream/src/vs/editor/browser/editorExtensions.js';
import { Registry } from '../../upstream/src/vs/platform/registry/common/platform.js';
import { ConfigurationTarget, IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { ConfigurationScope, Extensions, type IConfigurationRegistry } from '../../upstream/src/vs/platform/configuration/common/configurationRegistry.js';
import { IContextMenuService } from '../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { undoFocusedTree } from '../../../web/src/hooks/useResourceTreeSelection.js';
import type { FileTreePreferences } from '../../../web/src/components/workspace/fileTree/FileTreePreferences.js';
import { t } from '../../../shared/core/i18n/index.js';

UndoCommand.addImplementation(110, 'backyard.resourceTree', () => undoFocusedTree(getActiveElement()), EditorContextKeys.isComposing.toNegated());

// 当前宿主裁剪了原版 Files 贡献。沿原键注册到 Profile，未设置时保持逐层展示。
const compactFolders = 'explorer.compactFolders';
Registry.as<IConfigurationRegistry>(Extensions.Configuration).registerConfiguration({
  id: 'explorer', title: t('fileTree.ariaLabel'),
  properties: {
    [compactFolders]: { type: 'boolean', scope: ConfigurationScope.WINDOW, default: false, description: t('tree.compactDescription') },
  },
});

export function fileTreePreferences(accessor: ServicesAccessor): FileTreePreferences {
  const config = accessor.get(IConfigurationService);
  const menus = accessor.get(IContextMenuService);
  const notifications = accessor.get(INotificationService);
  const read = () => config.inspect<boolean>(compactFolders).userLocalValue === true;
  const toggle = () => {
    void config.updateValue(compactFolders, !read(), ConfigurationTarget.USER_LOCAL).catch(error => notifications.error(error));
  };
  return {
    read, toggle,
    subscribe(listener) {
      const subscription = config.onDidChangeConfiguration(event => {
        if (event.affectsConfiguration(compactFolders)) listener();
      });
      return () => subscription.dispose();
    },
    showMenu: anchor => menus.showContextMenu({
      getAnchor: () => anchor,
      getActions: () => [toAction({ id: 'backyard.fileTree.compactFolders', label: t('tree.compact'), checked: read(), run: toggle })],
    }),
  };
}
