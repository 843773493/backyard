import { t } from '../../../../shared/core/i18n/index.js';
import { CancellationTokenSource } from '../../../upstream/src/vs/base/common/cancellation.js';
import { Emitter } from '../../../upstream/src/vs/base/common/event.js';
import { Action2, MenuId, registerAction2 } from '../../../upstream/src/vs/platform/actions/common/actions.js';
import { IConfigurationService } from '../../../upstream/src/vs/platform/configuration/common/configuration.js';
import type { ServicesAccessor } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IQuickInputService } from '../../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import type { PluginInventoryResultDTO } from '@backyard/protocol/json/gateway/v2/service_plugin';
import { gateway } from '../../workspace/agentApi.js';
import { createManagementTargetLifecycle } from '../../workspace/managementTarget.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';
import { installedThemes } from './pluginInventory.js';

import { updateAppearanceSettings } from '../../theme/appearanceConfiguration.js';
import { APPEARANCE_SETTING } from '../../../../web/src/theme/backgroundImage.js';
import { readAppearanceSettings, themeSelectionKeys, type PluginThemeSelection } from '../../../../web/src/theme/appearance.js';

const previewChanged = new Emitter<void>();
let preview: { selection: PluginThemeSelection | null } | undefined;
export const onDidChangePluginThemePreview = previewChanged.event;
export const getPluginThemePreview = () => preview?.selection;

/** 所有主题入口只更新当前 profile 的覆盖层，不写 Gateway 插件绑定。 */
export function selectPluginTheme(configuration: IConfigurationService, selection: PluginThemeSelection | null,
  validate?: (current: PluginThemeSelection | null) => boolean): Promise<void> {
  return updateAppearanceSettings(configuration, current => {
    if (validate && !validate(current.theme)) return current;
    if (selection && workspaceContext.getSnapshot().gatewayId !== selection.gateway_id) throw new Error(t('appearance.themeGatewayChanged'));
    return { ...current, theme: selection };
  });
}

export function pluginThemeAssetUrl(selection: PluginThemeSelection, version: string, kind: 'background' | 'ornament' | 'texture' | 'scene', path = ''): string {
  const base = [selection.gateway_id, selection.package_id, version, selection.plugin_id, selection.theme_id].map(encodeURIComponent).join('/');
  const suffix = path ? '/' + path.split('/').map(encodeURIComponent).join('/') : '';
  return new URL(`/api/gateway/theme-packages/${base}/${kind}${suffix}`, location.href).href;
}

export async function loadInstalledThemes(gatewayId: string, signal: AbortSignal) {
  const inventory = await gateway.request<PluginInventoryResultDTO>('/api/gateway/service-plugins/inventory', {
    method: 'POST', target: { gateway_id: gatewayId }, body: JSON.stringify({ gateway_id: gatewayId }), signal,
  });
  if (inventory.gateway_id !== gatewayId) throw new Error(t('plugins.inventoryOwnerMismatch'));
  return installedThemes(inventory, gatewayId);
}

/** 每次应用解析原安装库存，不复制主题正文到 profile 或另建主题目录。 */
export function resolvePluginTheme(selection: PluginThemeSelection, inventory: PluginInventoryResultDTO) {
  if (workspaceContext.getSnapshot().gatewayId !== selection.gateway_id) throw new Error(t('appearance.themeGatewayChanged'));
  const resolved = installedThemes(inventory, selection.gateway_id).find(item =>
    themeSelectionKeys.every(key => item.selection[key] === selection[key]));
  if (!resolved) throw new Error(t('appearance.themeUnavailable', selection.package_id, selection.theme_id));
  return resolved;
}

export function sameTheme(left: PluginThemeSelection | null, right: PluginThemeSelection | null): boolean {
  return left === right || Boolean(left && right && themeSelectionKeys.every(key => left[key] === right[key]));
}

/** 聚焦只预览，确认才修改 profile；列表关闭或失效后不再应用临时主题。 */
export async function pickPluginTheme(configuration: IConfigurationService, quickInput: IQuickInputService,
  signal: AbortSignal, choices: () => ReturnType<typeof installedThemes>, canClear = (_theme: PluginThemeSelection | null) => true): Promise<void> {
  signal.throwIfAborted();
  const current = readAppearanceSettings(configuration.getValue(APPEARANCE_SETTING)).theme;
  const items: { label: string; description?: string; selection: PluginThemeSelection | null }[] = choices().map(
    ({ selection, theme, version, packageName }) => ({ label: theme.name, description: `${packageName} · ${version}`, selection }));
  if (canClear(current)) items.unshift({ label: t('appearance.disablePluginTheme'), selection: null });
  if (!items.length) return;
  const cancellation = new CancellationTokenSource();
  const cancel = () => cancellation.cancel();
  signal.addEventListener('abort', cancel, { once: true });
  let timer: ReturnType<typeof setTimeout> | undefined;
  let myPreview: typeof preview;
  try {
    const selected = await quickInput.pick(items, { placeHolder: t('appearance.selectPluginTheme'), matchOnDescription: true,
      activeItem: items.find(item => sameTheme(item.selection, current)),
      onDidFocus: ({ selection }) => {
        clearTimeout(timer);
        timer = setTimeout(() => {
          myPreview = preview = { selection };
          previewChanged.fire();
        }, 100);
      },
    }, cancellation.token);
    clearTimeout(timer);
    if (!selected) return;
    const { selection } = selected;
    await selectPluginTheme(configuration, selection, latest => {
      signal.throwIfAborted();
      if (selection && !choices().some(item => sameTheme(item.selection, selection))) {
        throw new Error(t('appearance.themeUnavailable', selection.package_id, selection.theme_id));
      }
      return selection !== null || sameTheme(latest, current);
    });
  } finally {
    clearTimeout(timer);
    signal.removeEventListener('abort', cancel);
    cancellation.dispose();
    if (myPreview && preview === myPreview) {
      preview = undefined;
      previewChanged.fire();
    }
  }
}

registerAction2(class extends Action2 {
  constructor() {
    super({ id: 'backyard.appearance.selectPluginTheme', title: { value: t('appearance.selectPluginTheme'), original: 'Select Plugin Theme' }, f1: true,
      menu: [{ id: MenuId.MenubarPreferencesMenu, group: '2_configuration', order: 9 }] });
  }
  async run(accessor: ServicesAccessor): Promise<void> {
    const configuration = accessor.get(IConfigurationService), quickInput = accessor.get(IQuickInputService);
    const { gatewayId } = await workspaceContext.ensureReady();
    if (!gatewayId) throw new Error(t('appearance.themeGatewayChanged'));
    const lifecycle = createManagementTargetLifecycle(t('appearance.themeGatewayChanged'), gatewayId);
    try {
      const choices = await loadInstalledThemes(gatewayId, lifecycle.signal);
      await pickPluginTheme(configuration, quickInput, lifecycle.signal, () => choices);
    } finally { lifecycle.dispose(); }
  }
});
