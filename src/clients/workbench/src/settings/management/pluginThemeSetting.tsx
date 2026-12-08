import { t } from '../../../../shared/core/i18n/index.js';
import type { PluginInventoryResultDTO } from '../../../../web/src/types/protocol_generated/boxteam/gateway/v2/service_plugin.js';
import { themeSelectionKeys, type AppearanceSettings, type PluginThemeSelection } from '../../../../web/src/theme/appearance.js';
import { errorSummary } from '../../../../web/src/utils/errorMessage.js';
import { installedThemes } from '../../extensions/packages/pluginInventory.js';

/** 选项来自当前入口安装库存，所选身份仍由原外观配置持有。 */
export function PluginThemeSetting({ gatewayId, settings, inventory, error, onChange }: {
  gatewayId: string;
  settings: AppearanceSettings;
  inventory?: PluginInventoryResultDTO;
  error?: unknown;
  onChange(selection: PluginThemeSelection | null): void;
}) {
  if (error) return <p className="bt-error-notice" role="alert">{errorSummary(error)}</p>;
  if (!inventory) return <p role="status">{t('gateway.control.loadingPage')}</p>;
  const themes = installedThemes(inventory, gatewayId);
  if (!themes.length && !settings.theme) return <p>{t('appearance.noInstalledThemes')}</p>;

  const current = settings.theme;
  const id = ({ selection }: typeof themes[number]) => JSON.stringify([selection.package_id, selection.plugin_id, selection.theme_id]);
  const selected = themes.find(({ selection }) => current && themeSelectionKeys.every(key => current[key] === selection[key]));
  return <label className="appearance-field">
    <span>{t('appearance.selectPluginTheme')}</span>
    <select value={selected ? id(selected) : current ? 'other' : ''} onChange={event => {
      const choice = themes.find(item => id(item) === event.currentTarget.value);
      onChange(choice?.selection ?? null);
    }}>
      <option value="">{t('appearance.disablePluginTheme')}</option>
      {current && !selected && <option value="other" disabled>{t('appearance.otherPluginThemeInUse')}</option>}
      {themes.map(item => <option key={id(item)} value={id(item)}>{item.theme.name}</option>)}
    </select>
  </label>;
}
