import { t } from '../../../shared/core/i18n/index.js';
import { basename, dirname, joinPath } from '../../upstream/src/vs/base/common/resources.js';
import { Sequencer } from '../../upstream/src/vs/base/common/async.js';
import { generateUuid } from '../../upstream/src/vs/base/common/uuid.js';
import type { IJSONSchema } from '../../upstream/src/vs/base/common/jsonSchema.js';
import { Registry } from '../../upstream/src/vs/platform/registry/common/platform.js';
import { ConfigurationScope, Extensions, type IConfigurationRegistry } from '../../upstream/src/vs/platform/configuration/common/configurationRegistry.js';
import { IFileService } from '../../upstream/src/vs/platform/files/common/files.js';
import { IUserDataProfilesService } from '../../upstream/src/vs/platform/userDataProfile/common/userDataProfile.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { Action2, MenuId, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IPreferencesService, type IOpenSettingsOptions } from '../../upstream/src/vs/workbench/services/preferences/common/preferences.js';
import { IWorkbenchConfigurationService } from '../../upstream/src/vs/workbench/services/configuration/common/configuration.js';
import { IRemoteAgentService } from '../../upstream/src/vs/workbench/services/remote/common/remoteAgentService.js';
import { IUserDataProfileService } from '../../upstream/src/vs/workbench/services/userDataProfile/common/userDataProfile.js';
import type { SettingsCategoryOptions } from '../settings/categories.js';
import { upgradeAppearanceSelection } from '../../../web/src/theme/migrations/v1_json_to_v2_json.js';
import { ConfigurationTarget, type IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { DEFAULT_APPEARANCE, readAppearanceSettings, surfaceRoles, ornamentRoles, themeSelectionKeys, localWallpaperKeys, localWallpaperSources, type AppearanceSettings, type BackgroundOverride } from '../../../web/src/theme/appearance.js';
import { assetIdPattern, buttonSlots, voiceSlots } from '../../../web/src/theme/buttonTextures.js';
import { APPEARANCE_SETTING, MAX_BACKGROUND_BLUR, readAppearanceBackground } from '../../../web/src/theme/backgroundImage.js';

export const appearanceAliases: Readonly<Record<string, string[]>> = {
  [APPEARANCE_SETTING + '.theme']: ['关闭插件主题', '插件主题', '主题配置', 'plugin theme'],
  [APPEARANCE_SETTING + '.overrides.background']: ['背景图片', '壁纸', 'wallpaper', 'background'],
  [APPEARANCE_SETTING + '.overrides.background.overlay']: ['背景遮罩', '遮罩', 'overlay'],
};

const appearanceWrites = new Sequencer();

/** 对同一外观对象的局部修改，在前一次保存生效后读取最新配置。 */
export function updateAppearanceSettings(configuration: IConfigurationService, change: (current: AppearanceSettings) => AppearanceSettings): Promise<void> {
  return appearanceWrites.queue(() => {
    const current = readAppearanceSettings(configuration.getValue(APPEARANCE_SETTING));
    const next = change(current);
    if (next === current) return Promise.resolve();
    return configuration.updateValue(APPEARANCE_SETTING, readAppearanceSettings(next), ConfigurationTarget.USER);
  });
}

const buttonStyleSchema: IJSONSchema = {
  type: 'object', additionalProperties: false,
  properties: { border_texture: { oneOf: [
    { type: 'object', additionalProperties: false, required: ['mode'], properties: { mode: { enum: ['none'] } } },
    { type: 'object', additionalProperties: false, required: ['mode', 'gateway_id', 'asset_id', 'slice'],
      properties: { mode: { enum: ['image'] }, gateway_id: { type: 'string', minLength: 1 },
        asset_id: { type: 'string', pattern: assetIdPattern }, slice: { type: 'integer', minimum: 1 } } },
  ] } },
};
const voiceButtonStyleSchema: IJSONSchema = {
  ...buttonStyleSchema,
  properties: { ...buttonStyleSchema.properties, icon_image: {
    type: 'object', additionalProperties: false, required: ['gateway_id', 'asset_id'],
    properties: { gateway_id: { type: 'string', minLength: 1 }, asset_id: { type: 'string', pattern: assetIdPattern } },
  } },
};
const themeIdentity = {
  type: 'object', additionalProperties: false, required: [...themeSelectionKeys],
  properties: Object.fromEntries(themeSelectionKeys.map(key => [key, { type: 'string', minLength: 1 }])),
} satisfies IJSONSchema;

Registry.as<IConfigurationRegistry>(Extensions.Configuration).registerConfiguration({
  id: 'backyard.appearance', title: t('appearance.title'),
  properties: {
    [APPEARANCE_SETTING]: {
      type: 'object', scope: ConfigurationScope.MACHINE, default: DEFAULT_APPEARANCE,
      tags: Object.values(appearanceAliases).flat(),
      description: t('appearance.pluginThemeDescription'), additionalProperties: false,
      properties: {
        theme: {
          ...themeIdentity, type: ['object', 'null'], default: null,
        },
        overrides: {
          type: 'object', default: {}, additionalProperties: false,
          properties: {
            colors: { type: 'object', additionalProperties: { type: 'string', pattern: '^#(?:[a-fA-F0-9]{6}|[a-fA-F0-9]{8})$' } },
            controls: { type: 'object', additionalProperties: false, properties: {
              button: { type: 'object', additionalProperties: false, properties: {
                default: buttonStyleSchema,
                slots: { type: 'object', additionalProperties: false,
                  properties: Object.fromEntries(buttonSlots.map(slot => [slot, voiceSlots.includes(slot) ? voiceButtonStyleSchema : buttonStyleSchema])) },
              } },
            } },
            background: {
              type: 'object', additionalProperties: false,
              not: { required: ['image', 'scene'] },
              properties: {
                scene: { oneOf: [themeIdentity, {
                  type: 'object', additionalProperties: false, required: [...localWallpaperKeys], properties: {
                    gateway_id: { type: 'string', minLength: 1 }, source: { enum: [...localWallpaperSources] },
                    library_id: { type: 'string', pattern: '^[a-f0-9]{64}$' },
                    project_id: { type: 'string', minLength: 1 },
                  },
                }] },
                playback: { type: 'object', additionalProperties: false, properties: {
                  mode: { enum: ['motion', 'still'] }, fit: { enum: ['cover', 'contain'] },
                } },
                image: { type: 'string', pattern: '^(https?://.+)?$', description: t('appearance.imageDescription') },
                position: { type: 'string', description: t('appearance.positionDescription') },
                size: { type: 'string', description: t('appearance.sizeDescription') },
                repeat: { type: 'string', enum: ['no-repeat', 'repeat', 'repeat-x', 'repeat-y', 'space', 'round'] },
                overlay: { type: 'string', description: t('appearance.overlayDescription') },
                blur: { type: 'integer', minimum: 0, maximum: MAX_BACKGROUND_BLUR, description: t('appearance.backgroundBlurDescription') },
                readingBlur: { type: 'integer', minimum: 0, maximum: MAX_BACKGROUND_BLUR, description: t('appearance.readingBlurDescription') },
              },
            },
            surfaces: {
              type: 'object', additionalProperties: false,
              properties: Object.fromEntries(surfaceRoles.map(role => [role, {
                type: 'object', additionalProperties: false, properties: {
                  radius: { type: 'integer', minimum: 0, maximum: 32 }, blur: { type: 'integer', minimum: 0, maximum: 24 },
                  border_width: { type: 'integer', minimum: 0, maximum: 4 },
                  border_color: { type: 'string', pattern: '^#(?:[a-fA-F0-9]{6}|[a-fA-F0-9]{8})$' },
                  shadow: { type: 'string', enum: ['none', 'subtle', 'elevated'] },
                  saturation: { type: 'integer', minimum: 0, maximum: 200 },
                  ...(role === 'composer' ? { ornament: {
                    type: 'object', additionalProperties: false,
                    anyOf: [{ maxProperties: 0 }, { required: [...ornamentRoles] }],
                    properties: Object.fromEntries(ornamentRoles.map(key => [key, { type: 'string', pattern: '^https?://.+' }])),
                  } } : {}),
                  ...(role === 'sidebar' ? { fade: { type: 'string', enum: ['none', 'outer-corners'] } } : {}),
                  tint: { type: 'object', additionalProperties: false, properties: Object.fromEntries(['top', 'middle', 'bottom'].map(key => [key, {
                    type: 'string', pattern: '^#(?:[a-fA-F0-9]{6}|[a-fA-F0-9]{8})$',
                  }])) },
                },
              }])),
            },
          },
        },
      },
    },
  },
});

registerAction2(class extends Action2 {
  constructor() {
    super({ id: 'backyard.appearance.open', title: { value: t('appearance.title'), original: 'Backyard Appearance' }, f1: true,
      menu: [
        { id: MenuId.GlobalActivity, group: '2_configuration', order: 8 },
        { id: MenuId.MenubarPreferencesMenu, group: '2_configuration', order: 8 },
      ] });
  }
  async run(accessor: ServicesAccessor, advanced = false): Promise<void> {
    const options: IOpenSettingsOptions & SettingsCategoryOptions = {
      settingsCategory: 'client', settingsSection: 'appearance', jsonEditor: false,
      revealAppearance: advanced ? 'advanced' : undefined,
    };
    await accessor.get(IPreferencesService).openSettings(options);
  }
});

registerAction2(class extends Action2 {
  constructor() {
    super({ id: 'backyard.appearance.upgradeSelection', title: {
      value: t('appearance.upgradeSelection'), original: 'Upgrade Backyard Theme Selection',
    }, f1: true });
  }
  async run(accessor: ServicesAccessor): Promise<void> {
    const configuration = accessor.get(IWorkbenchConfigurationService);
    const notifications = accessor.get(INotificationService);
    const files = accessor.get(IFileService);
    const profiles = accessor.get(IUserDataProfilesService);
    const profileService = accessor.get(IUserDataProfileService);
    const remote = accessor.get(IRemoteAgentService);
    const setting = configuration.inspect(APPEARANCE_SETTING);
    const useRemote = setting.userRemoteValue !== undefined;
    const original = useRemote ? setting.userRemoteValue : setting.userLocalValue;
    const upgraded = upgradeAppearanceSelection(original);
    if (!upgraded) {
      notifications.info(t('appearance.noSelectionUpgrade'));
      return;
    }
    const localSettings = () => (configuration.isSettingAppliedForAllProfiles(APPEARANCE_SETTING)
      ? profiles.defaultProfile : profileService.currentProfile).settingsResource;
    const settingsPath = useRemote ? (await remote.getEnvironment())?.settingsPath : localSettings();
    if (!settingsPath) throw new Error(t('appearance.selectionUpgradeSourceChanged'));
    const before = await files.readFile(settingsPath);
    const backup = joinPath(dirname(settingsPath), `${basename(settingsPath)}.theme-backup-${generateUuid()}`);
    await files.createFile(backup, before.value, { overwrite: false });
    const latest = configuration.inspect(APPEARANCE_SETTING);
    if (before.etag !== (await files.readFile(settingsPath)).etag
        || (!useRemote && localSettings().toString() !== settingsPath.toString())
        || JSON.stringify(useRemote ? latest.userRemoteValue : latest.userLocalValue) !== JSON.stringify(original)) {
      throw new Error(t('appearance.selectionUpgradeSourceChanged'));
    }
    await configuration.updateValue(APPEARANCE_SETTING, upgraded,
      useRemote ? ConfigurationTarget.USER_REMOTE : ConfigurationTarget.USER_LOCAL);
    notifications.info(t('appearance.selectionUpgradeComplete', backup.path));
  }
});

export function patchAppearanceBackground(current: AppearanceSettings, patch: BackgroundOverride): AppearanceSettings {
  const background = { ...current.overrides.background, ...patch };
  if (patch.playback) {
    const playback = { ...current.overrides.background?.playback, ...patch.playback };
    if (playback.fit === undefined) delete playback.fit;
    background.playback = Object.keys(playback).length ? playback : undefined;
  }
  for (const key of Object.keys(background) as (keyof BackgroundOverride)[]) {
    if (background[key] === undefined) delete background[key];
  }
  const { scene: _scene, playback: _playback, ...image } = background;
  readWorkbenchBackground(image);
  const overrides = { ...current.overrides };
  if (Object.keys(background).length) overrides.background = background;
  else delete overrides.background;
  return { ...current, overrides };
}

/** 原生 JSON 编辑与设置页共用的配置值校验。 */
export function readWorkbenchBackground(value: unknown) {
  const background = readAppearanceBackground(value);
  // 纯色遮罩与既有渐变共用同一背景链路，插件只声明颜色，不提供选择器。
  if (/^#(?:[a-fA-F0-9]{6}|[a-fA-F0-9]{8})$/.test(background.overlay)) {
    background.overlay = `linear-gradient(${background.overlay}, ${background.overlay})`;
  }
  for (const [key, property] of [['position', 'background-position'], ['size', 'background-size'], ['repeat', 'background-repeat'], ['overlay', 'background-image']] as const) {
    if (!CSS.supports(property, background[key])) throw new Error(t('appearance.invalidCss', APPEARANCE_SETTING, key, background[key]));
  }
  return background;
}
