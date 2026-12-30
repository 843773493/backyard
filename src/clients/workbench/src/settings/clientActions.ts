import { registerClientAction } from '../../../web/src/api/clientActions.js';
import { readAppearanceSettings } from '../../../web/src/theme/appearance.js';
import { APPEARANCE_SETTING } from '../../../web/src/theme/backgroundImage.js';
import { StringSHA1 } from '../../upstream/src/vs/base/common/hash.js';
import { Sequencer } from '../../upstream/src/vs/base/common/async.js';
import { ConfigurationTarget, type IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import type { IWorkbenchThemeService } from '../../upstream/src/vs/workbench/services/themes/common/workbenchThemeService.js';
import { createValidator } from '../../upstream/src/vs/workbench/services/preferences/common/preferencesValidation.js';
import type { IUserDataProfileService } from '../../upstream/src/vs/workbench/services/userDataProfile/common/userDataProfile.js';
import { loadInstalledThemes, sameTheme, selectPluginTheme } from '../extensions/packages/pluginThemes.js';
import { patchAppearanceBackground, updateAppearanceSettings } from '../theme/appearanceConfiguration.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { questionNotificationsSetting, replyNotificationsSetting, readReplyNotifications, replyNotificationAvailability,
  updateReplyNotifications } from '../notifications/replyNotifications.js';
import { background, colorTheme, overlay, pluginTheme, profileDefinition, profileFields, profileRevision } from './profileFields.js';

const overlayColor = /^#(?:[a-fA-F0-9]{6}|[a-fA-F0-9]{8})$/;
const writes = new Sequencer();

export function registerWorkbenchSettings(configuration: IConfigurationService, themes: IWorkbenchThemeService,
  profiles: IUserDataProfileService) {
  return registerClientAction('settings', async (request, context): Promise<Record<string, unknown>> => {
    const { action, remove } = request;
    const profile = profiles.currentProfile;
    const gateway = workspaceContext.getSnapshot().gatewayId;
    const sameOwner = () => !context.signal.aborted && profile.id === profiles.currentProfile.id
      && gateway === workspaceContext.getSnapshot().gatewayId;
    if (action === 'read' && request.revision != null && request.revision !== profileRevision()) return { state: 'conflict' };
    if (action === 'search') {
      const page = profileFields(String(request.query ?? ''), Number(request.offset), Number(request.limit), true);
      return { state: 'listed', profile: profile.name, revision: profileRevision(), items: page.items.map(row => ({
        id: '/' + row.key, name: row.label.slice(0, 180), evidence: row.evidence.slice(0, 180), domain: 'client', rank: row.rank,
      })), next_offset: page.next };
    }
    const key = action === 'read' ? String(request.identity).replace(/^\//, '') : String(request.setting);
    const definition = profileDefinition(key);
    const invalid = { state: 'rejected', reason: 'invalid_setting' };
    if (!definition || !['read', 'preview', 'apply'].includes(String(action))) return invalid;
    const appearance = [pluginTheme, background, overlay].includes(key);
    const notification = key === questionNotificationsSetting ? 'questions' :
      key === replyNotificationsSetting + '.sound' ? 'sound' : key === replyNotificationsSetting + '.enabled' ? 'enabled' : null;
    const root = appearance ? APPEARANCE_SETTING : notification && notification !== 'questions' ? replyNotificationsSetting : key;
    const inspect = () => configuration.inspect(root);
    const readAppearance = () => readAppearanceSettings(configuration.getValue(APPEARANCE_SETTING));
    const selected = readAppearance().theme;
    const value = remove ? key === background ? 'follow_theme' : appearance ? null : undefined : request.value;
    const choices = key === pluginTheme && gateway && (action === 'read' || value !== null)
      ? await loadInstalledThemes(gateway, context.signal) : [];
    const palette = key === colorTheme && (action === 'read' || value !== undefined) ? await themes.getColorThemes() : [];
    if (!sameOwner()) return { state: 'conflict' };
    const read = () => {
      if (notification) return readReplyNotifications(configuration)[notification];
      if (key === colorTheme) return themes.getColorTheme().settingsId;
      if (!appearance) return configuration.getValue(key);
      const { theme, overrides } = readAppearance();
      if (key === pluginTheme) return choices.find(item => sameTheme(item.selection, theme))?.theme.name ?? theme?.theme_id ?? null;
      const bg = overrides.background;
      if (key === background) return bg?.scene ? 'scene' : bg?.image === undefined ? 'follow_theme' : bg.image ? 'custom_image' : 'off';
      return bg?.overlay === undefined ? null : bg.overlay === 'none' || overlayColor.test(bg.overlay) ? bg.overlay : 'custom';
    };
    const current = read();
    if (action === 'read') {
      return { state: 'read', id: '/' + key, profile: profile.name, effective: current, writable: inspect().policyValue === undefined,
        type: appearance ? 'string' : definition.type, description: definition.description?.slice(0, 256),
        ...(notification && { permission: replyNotificationAvailability() }),
        enum: key === pluginTheme ? choices.slice(0, 100).map(c => c.theme.name) : key === colorTheme
          ? palette.slice(0, 100).map(theme => theme.settingsId) : key === background ? ['off', 'follow_theme'] : definition.enum };
    }
    const target = choices.filter(c => c.theme.name === value);
    const color = palette.filter(theme => theme.settingsId === value);
    if (inspect().policyValue !== undefined) return { state: 'denied' };
    if (key === pluginTheme) {
      if (value !== null && target.length !== 1) return invalid;
    } else if (key === background) {
      if (value !== 'off' && value !== 'follow_theme') return invalid;
    } else if (key === overlay) {
      if (value !== null && value !== 'none' && (typeof value !== 'string' || !overlayColor.test(value))) return invalid;
    } else if (key === colorTheme) {
      if (value !== undefined && color.length !== 1) return invalid;
    } else if (!remove && (createValidator(definition)(value) || definition.enum && !definition.enum.includes(value)
      || (definition.type === 'integer' ? !Number.isInteger(value) : typeof value !== definition.type))) return invalid;
    // 比较原 Profile 的相关设置与库存选择，不把路径、背景正文或其他覆盖发送给模型。
    const baseline = () => {
      const state = inspect(), hash = new StringSHA1();
      hash.update(JSON.stringify([profile.id, gateway, state.userLocalValue, state.value, state.policyValue, target[0]?.selection, color[0]?.id]));
      return hash.digest();
    };
    if (action === 'preview') return { state: 'preview', profile: profile.name, setting: '/' + key, before: current,
      after: remove ? { inherit: true } : value, baseline: baseline(), activation: 'profile' };
    return writes.queue(async () => {
      const valid = () => sameOwner() && request.baseline === baseline() && inspect().policyValue === undefined;
      if (!valid()) return { state: 'conflict' };
      await context.begin();
      if (!valid()) return { state: 'conflict' };
      let conflict = false;
      if (key === pluginTheme) {
        await selectPluginTheme(configuration, target[0]?.selection ?? null, theme => !(conflict = !valid() || !sameTheme(theme, selected)));
      } else if (appearance) {
        await updateAppearanceSettings(configuration, original => {
          if (!valid()) { conflict = true; return original; }
          return patchAppearanceBackground(original, key === background
            ? { image: value === 'off' ? '' : undefined, scene: undefined }
            : { overlay: typeof value === 'string' ? value : undefined });
        });
      } else if (key === colorTheme && value !== undefined) {
        await themes.setColorTheme(color[0], ConfigurationTarget.USER_LOCAL);
      } else if (notification) {
        await updateReplyNotifications(configuration, notification, value as boolean | undefined, () => !(conflict = !valid()));
      } else {
        await configuration.updateValue(key, value, ConfigurationTarget.USER_LOCAL);
      }
      if (conflict) return { state: 'conflict' };
      if (!sameOwner()) return { state: 'unknown' };
      const actual = read();
      const applied = value === undefined ? (notification && notification !== 'questions'
        ? !Object.hasOwn(inspect().userLocalValue ?? {}, notification) : inspect().userLocalValue === undefined) : actual === value;
      return { state: applied ? 'applied' : 'not_effective', setting: '/' + key, actual };
    });
  });
}
