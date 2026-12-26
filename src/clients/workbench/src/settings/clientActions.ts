import { managePackage, type PackageServices } from './packageManagement.js';
import { t } from '../../../shared/core/i18n/index.js';
import { registerClientAction } from '../../../web/src/api/clientActions.js';
import { ConfigurationTarget, type IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import type { IDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import type { IWorkbenchThemeService } from '../../upstream/src/vs/workbench/services/themes/common/workbenchThemeService.js';
import type { IUserDataProfileService } from '../../upstream/src/vs/workbench/services/userDataProfile/common/userDataProfile.js';
import { requestClientUpdate } from './clientUpdate.js';
import { readReplyNotifications, replyNotificationAvailability, updateReplyNotifications } from '../notifications/replyNotifications.js';

type Data = Record<string, unknown>;

export function registerWorkbenchSettings(configuration: IConfigurationService, themes: IWorkbenchThemeService,
  profiles: IUserDataProfileService, dialogs: IDialogService, packages: PackageServices) {
  function preferences() {
    const notifications = readReplyNotifications(configuration);
    return {
      theme: themes.getColorTheme().settingsId,
      font_size: configuration.getValue<number>('editor.fontSize'),
      word_wrap: configuration.getValue<string>('editor.wordWrap'),
      notifications: notifications.enabled, sound: notifications.sound,
    };
  }
  return registerClientAction('workbench_settings', async (request, context): Promise<Data> => {
    const { action, setting, value } = request;
    const profile = profiles.currentProfile;
    const confirm = async (detail: string) => {
      context.signal.throwIfAborted();
      const result = await dialogs.confirm({
        type: 'question', message: t('settings.assisted.confirm', profile.name),
        detail: [detail, context.headers.get('X-Backyard-Target-Gateway-Id'),
          context.headers.get('X-Backyard-Workspace-Id')].join('\n'),
        primaryButton: t('settings.assisted.allow'),
      });
      context.signal.throwIfAborted();
      return result.confirmed && profiles.currentProfile.id === profile.id;
    };
    if (action === 'search_packages' || action === 'install_package' || action === 'enable_plugin') {
      return managePackage(request, context, confirm, packages);
    }
    if (action !== 'set' && Object.keys(request).length === 1) {
      if (action === 'read') {
        if (!await confirm(t('settings.assisted.read'))) return { state: 'cancelled' };
        const available = await themes.getColorThemes();
        context.signal.throwIfAborted();
        return { state: 'read', ...preferences(), permission: replyNotificationAvailability(),
          themes: available.slice(0, 100).map(theme => theme.settingsId) };
      }
      if (action === 'check_update' || action === 'prepare_update' || action === 'update_status') {
        return requestClientUpdate(action, context, confirm);
      }
    }
    if (action !== 'set' || Object.keys(request).length !== 3) return { state: 'invalid' };
    const before = preferences();
    let write: () => Promise<unknown>;
    let label: string;
    switch (setting) {
      case 'theme': {
        const matches = (await themes.getColorThemes()).filter(theme => theme.settingsId === value);
        if (matches.length !== 1 || typeof value !== 'string') return { state: 'invalid' };
        label = t('settings.assisted.theme');
        write = () => themes.setColorTheme(matches[0], ConfigurationTarget.USER_LOCAL);
        break;
      }
      case 'font_size':
        if (typeof value !== 'number' || !Number.isInteger(value) || value < 6 || value > 100) return { state: 'invalid' };
        label = t('settings.assisted.fontSize');
        write = () => configuration.updateValue('editor.fontSize', value, ConfigurationTarget.USER_LOCAL);
        break;
      case 'word_wrap':
        if (typeof value !== 'string' || !['on', 'off', 'bounded', 'wordWrapColumn'].includes(value)) return { state: 'invalid' };
        label = t('settings.assisted.wrap');
        write = () => configuration.updateValue('editor.wordWrap', value, ConfigurationTarget.USER_LOCAL);
        break;
      case 'notifications':
      case 'sound':
        if (typeof value !== 'boolean') return { state: 'invalid' };
        label = t(setting === 'notifications' ? 'settings.notifications.enabled' : 'settings.notifications.sound');
        write = () => updateReplyNotifications(configuration, setting === 'notifications' ? 'enabled' : 'sound', value);
        break;
      default: return { state: 'invalid' };
    }
    const previous = before[setting];
    if (!await confirm(t('settings.assisted.change', label, String(previous), String(value)))) return { state: 'cancelled' };
    await context.begin();
    if (profiles.currentProfile.id !== profile.id || preferences()[setting] !== previous) return { state: 'conflict' };
    await write();
    const actual = preferences()[setting];
    return { state: actual === value ? 'applied' : 'not_effective', setting, actual,
      ...((setting === 'notifications' || setting === 'sound') && { permission: replyNotificationAvailability() }) };
  });
}
