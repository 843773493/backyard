import PanelFeedback from '../../../../web/src/components/feedback/PanelFeedback.js';
import { t } from '../../../../shared/core/i18n/index.js';
import type { PluginInventoryResultDTO } from '../../../../web/src/types/protocol_generated/backyard/gateway/v2/service_plugin.js';
import { themeSelectionKeys, type AppearanceSettings, type PluginThemeSelection } from '../../../../web/src/theme/appearance.js';
import { errorSummary } from '../../../../web/src/utils/errorMessage.js';
import { installedThemes } from '../../extensions/packages/pluginInventory.js';
import { SearchDropdownField, type SearchDropdownChoice } from '../../../../web/src/components/overlays/SearchDropdownField.js';

/** 选项来自当前入口安装库存，所选身份仍由原外观配置持有。 */
export function PluginThemeSetting({ gatewayId, settings, inventory, error, retry, onChange }: {
  gatewayId: string;
  settings: AppearanceSettings;
  inventory?: PluginInventoryResultDTO;
  error?: unknown;
  retry(): void;
  onChange(selection: PluginThemeSelection | null): void;
}) {
  const themes = inventory ? installedThemes(inventory, gatewayId) : [];
  const current = settings.theme;
  const id = ({ selection }: typeof themes[number]) => JSON.stringify([selection.package_id, selection.plugin_id, selection.theme_id]);
  const selected = themes.find(({ selection }) => current && themeSelectionKeys.every(key => current[key] === selection[key]));
  const label = t('appearance.selectPluginTheme');
  return <div className="appearance-field">
    <span>{label} {!!error && <PanelFeedback message={errorSummary(error)} retry={retry} />}</span>
    <SearchDropdownField<SearchDropdownChoice & { selection: PluginThemeSelection | null }>
      label={label} disabled={!inventory && !current} selected={selected ? id(selected) : current ? undefined : ''}
      caption={current && !selected ? current.theme_id : !inventory && !error ? t('appearance.loadingThemes')
        : !current && inventory && !themes.length ? t('appearance.noInstalledThemes') : undefined}
      fixed={[{ id: '', label: t('appearance.disablePluginTheme'), selection: null }]}
      items={themes.map(item => ({ id: id(item), label: item.theme.name, description: item.packageName, selection: item.selection }))}
      onSelect={choice => onChange(choice.selection)} />
  </div>;
}
