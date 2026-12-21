import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import { watchPluginInventory } from '../../../../web/src/api/pluginInventory.js';
import type { PluginInventoryResultDTO } from '../../../../web/src/types/protocol_generated/backyard/gateway/v2/service_plugin.js';
import type { AppearanceSettings, BackgroundOverride, PluginThemeSelection } from '../../../../web/src/theme/appearance.js';
import { BackgroundSourceSettings } from './backgroundSourceSettings.js';
import { PluginThemeSetting } from './pluginThemeSetting.js';
import { restoreAppearanceReadingState, type AppearanceReadingState } from './appearanceReadingState.js';
import type { SettingsCategoryOptions } from '../categories.js';

export function AppearanceSettingsPage({ gatewayId, settings, readingState, reveal, selectColorTheme, selectTheme, updateBackground, openJson }: {
  gatewayId: string;
  settings: AppearanceSettings;
  readingState?: AppearanceReadingState;
  reveal?: SettingsCategoryOptions['revealAppearance'];
  selectColorTheme(): void;
  selectTheme(selection: PluginThemeSelection | null): void;
  updateBackground(patch: BackgroundOverride): Promise<void>;
  openJson(): void;
}) {
  const [inventory, setInventory] = useState<PluginInventoryResultDTO>();
  const [attempt, retryInventory] = useState(0);
  const [inventoryError, setInventoryError] = useState<unknown>();
  const root = useRef<HTMLDivElement>(null);
  const [advancedOpen, setAdvancedOpen] = useState(() => readingState?.expanded.includes('advanced') ?? false);
  useLayoutEffect(() => {
    const view = root.current;
    if (!view) return;
    if (reveal) {
      const section = view.querySelector<HTMLDetailsElement>(`details[data-appearance-anchor="${reveal}"]`)!;
      section.open = true;
      section.scrollIntoView({ block: 'start' });
      section.querySelector('summary')?.focus({ preventScroll: true });
    } else if (readingState) {
      restoreAppearanceReadingState(view, readingState);
    }
  }, [readingState, reveal]);
  useEffect(() => {
    const controller = new AbortController();
    setInventoryError(undefined);
    void watchPluginInventory({ gateway_id: gatewayId }, controller.signal, setInventory)
      .catch(cause => { if (!controller.signal.aborted) setInventoryError(cause); });
    return () => controller.abort();
  }, [gatewayId, attempt]);
  return <div ref={root} tabIndex={-1} className="appearance-settings" data-management-page="appearance">
    <section className="appearance-settings-group" aria-label={t('appearance.themeSection')}>
      <h3>{t('appearance.themeSection')}</h3>
      <div className="appearance-section" data-appearance-anchor="colors">
        <h4>{t('appearance.baseColors')}</h4>
        <p>{t('gateway.theme.workbenchThemeDetail')}</p>
        <button type="button" className="button-with-icon" onClick={selectColorTheme}>{t('gateway.theme.selectColorTheme')}</button>
      </div>
      <div className="appearance-section" data-appearance-anchor="plugin-theme">
        <h4>{t('appearance.pluginThemes')}</h4>
        <p>{t('appearance.pluginThemeHelp')}</p>
        <PluginThemeSetting gatewayId={gatewayId} settings={settings}
          inventory={inventory} error={inventoryError} retry={() => retryInventory(value => value + 1)} onChange={selectTheme} />
      </div>
    </section>
    <section className="appearance-settings-group" aria-label={t('appearance.backgroundSection')}>
      <h3>{t('appearance.backgroundSection')}</h3>
      <BackgroundSourceSettings gatewayId={gatewayId} settings={settings} inventory={inventory}
        inventoryError={inventoryError} initialExpanded={readingState?.expanded} update={updateBackground} openJson={openJson} />
    </section>
    <details className="appearance-section appearance-advanced" data-appearance-anchor="advanced"
      open={advancedOpen} onToggle={event => setAdvancedOpen(event.currentTarget.open)}>
      <summary>{t('appearance.advancedSection')}</summary>
      <p>{t('appearance.advancedDescription')}</p>
      <button type="button" className="button-with-icon" onClick={openJson}>{t('appearance.editJson')}</button>
    </details>
  </div>;
}
