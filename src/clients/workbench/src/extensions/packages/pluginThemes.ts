import { t } from '../../../../shared/core/i18n/index.js';
import { Action2, MenuId, registerAction2 } from '../../../upstream/src/vs/platform/actions/common/actions.js';
import { IConfigurationService } from '../../../upstream/src/vs/platform/configuration/common/configuration.js';
import type { ServicesAccessor } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IQuickInputService } from '../../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { onGatewayTokenInvalidated } from '../../../../web/src/api/http.js';
import type { PluginInventoryResultDTO } from '../../../../web/src/types/protocol_generated/boxteam/gateway/v2/service_plugin.js';
import { gateway } from '../../workspace/agentApi.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';
import { installedThemes } from './pluginInventory.js';
import { IPreferencesService, type IOpenSettingsOptions } from '../../../upstream/src/vs/workbench/services/preferences/common/preferences.js';
import type { SettingsCategoryOptions } from '../../settings/categories.js';

import { updateAppearanceSettings } from '../../theme/appearanceConfiguration.js';
import { themeSelectionKeys, type PluginThemeSelection } from '../../../../web/src/theme/appearance.js';

/** 所有主题入口只更新当前 profile 的覆盖层，不写 Gateway 插件绑定。 */
export function selectPluginTheme(configuration: IConfigurationService, selection: PluginThemeSelection | null): Promise<void> {
  return updateAppearanceSettings(configuration, current => {
    if (selection && workspaceContext.getSnapshot().gatewayId !== selection.gateway_id) throw new Error(t('appearance.themeGatewayChanged'));
    return { ...current, theme: selection };
  });
}

export function pluginThemeAssetUrl(selection: PluginThemeSelection, version: string, kind: 'background' | 'ornament' | 'texture' | 'scene', path = ''): string {
  const base = [selection.gateway_id, selection.package_id, version, selection.plugin_id, selection.theme_id].map(encodeURIComponent).join('/');
  const suffix = path ? '/' + path.split('/').map(encodeURIComponent).join('/') : '';
  return new URL(`/api/gateway/theme-packages/${base}/${kind}${suffix}`, location.href).href;
}

/** 每次应用解析原安装库存，不复制主题正文到 profile 或另建主题目录。 */
export function resolvePluginTheme(selection: PluginThemeSelection, inventory: PluginInventoryResultDTO) {
  if (workspaceContext.getSnapshot().gatewayId !== selection.gateway_id) throw new Error(t('appearance.themeGatewayChanged'));
  const resolved = installedThemes(inventory, selection.gateway_id).find(item =>
    themeSelectionKeys.every(key => item.selection[key] === selection[key]));
  if (!resolved) throw new Error(t('appearance.themeUnavailable', selection.package_id, selection.theme_id));
  return resolved;
}

export const openPluginThemeSettings = 'boxteam.appearance.openPluginThemeSettings';
registerAction2(class extends Action2 {
  constructor() {
    super({ id: openPluginThemeSettings, title: { value: t('appearance.selectPluginTheme'), original: 'Select Plugin Theme' }, f1: false });
  }
  async run(accessor: ServicesAccessor, themePlugin: NonNullable<SettingsCategoryOptions['themePlugin']>): Promise<void> {
    const options: IOpenSettingsOptions & SettingsCategoryOptions = { settingsCategory: 'client', managementPage: 'theme', jsonEditor: false, query: '', themePlugin };
    await accessor.get(IPreferencesService).openSettings(options);
  }
});

registerAction2(class extends Action2 {
  constructor() {
    super({ id: 'boxteam.appearance.selectPluginTheme', title: { value: t('appearance.selectPluginTheme'), original: 'Select Plugin Theme' }, f1: true,
      menu: [{ id: MenuId.MenubarPreferencesMenu, group: '2_configuration', order: 9 }] });
  }
  async run(accessor: ServicesAccessor): Promise<void> {
    const configuration = accessor.get(IConfigurationService), quickInput = accessor.get(IQuickInputService);
    const { gatewayId } = await workspaceContext.ensureReady();
    if (!gatewayId) throw new Error(t('appearance.themeGatewayChanged'));
    const abort = new AbortController();
    const unsubscribe = workspaceContext.subscribe(() => {
      if (workspaceContext.getSnapshot().gatewayId !== gatewayId) abort.abort(new Error(t('appearance.themeGatewayChanged')));
    });
    const unsubscribeToken = onGatewayTokenInvalidated(0, () => abort.abort(new Error(t('appearance.themeGatewayChanged'))));
    try {
      const inventory = await gateway.request<PluginInventoryResultDTO>('/api/gateway/service-plugins/inventory', {
        method: 'POST', body: JSON.stringify({ gateway_id: gatewayId }), signal: abort.signal,
      });
      const items: { label: string; description?: string; selection: PluginThemeSelection | null }[] = [
        { label: t('appearance.disablePluginTheme'), selection: null },
        ...installedThemes(inventory, gatewayId).map(({ selection, theme, version, packageName }) => ({
          label: theme.name, description: `${packageName} · ${version}`, selection,
        })),
      ];
      abort.signal.throwIfAborted();
      const selected = await quickInput.pick(items, { placeHolder: t('appearance.selectPluginTheme'), matchOnDescription: true });
      abort.signal.throwIfAborted();
      if (selected) await selectPluginTheme(configuration, selected.selection);
    } finally { unsubscribe(); unsubscribeToken(); }
  }
});
