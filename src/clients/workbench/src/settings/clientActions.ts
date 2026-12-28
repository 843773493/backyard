import { managePackage, type PackageServices } from './packageManagement.js';
import { t } from '../../../shared/core/i18n/index.js';
import { registerClientAction } from '../../../web/src/api/clientActions.js';
import { ConfigurationTarget, type IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import type { IWorkbenchThemeService } from '../../upstream/src/vs/workbench/services/themes/common/workbenchThemeService.js';
import type { IUserDataProfileService } from '../../upstream/src/vs/workbench/services/userDataProfile/common/userDataProfile.js';
import { requestClientUpdate } from './clientUpdate.js';
import { readReplyNotifications, replyNotificationAvailability, updateReplyNotifications } from '../notifications/replyNotifications.js';

type Data = Record<string, unknown>;

export function registerWorkbenchSettings(configuration: IConfigurationService, themes: IWorkbenchThemeService,
  profiles: IUserDataProfileService, packages: PackageServices) {
  function preferences() {
    const notifications = readReplyNotifications(configuration);
    return {
      theme: themes.getColorTheme().settingsId,
      font_size: configuration.getValue<number>('editor.fontSize'),
      word_wrap: configuration.getValue<string>('editor.wordWrap'),
      notifications: notifications.enabled, question_notifications: notifications.questions, sound: notifications.sound,
    };
  }
  function notificationStatus() {
    const permission = replyNotificationAvailability();
    if (permission === 'granted' || permission === 'native') return { permission };
    return { permission, reason: t(`settings.notifications.permission.${permission}`),
      entry: t('settings.notifications.title') + (permission === 'default' ? ' → ' + t('settings.notifications.requestPermission') : '') };
  }
  return registerClientAction('workbench_settings', async (request, context): Promise<Data> => {
    const { action, setting, value } = request;
    const profile = profiles.currentProfile;
    if (action === 'search_packages' || action === 'install_package' || action === 'enable_plugin') {
      return managePackage(request, context, packages);
    }
    if (action !== 'set' && Object.keys(request).length === 1) {
      if (action === 'read') {
        const available = await themes.getColorThemes();
        context.signal.throwIfAborted();
        if (profiles.currentProfile.id !== profile.id) return { state: 'conflict' };
        return { state: 'read', ...preferences(), ...notificationStatus(),
          themes: available.slice(0, 100).map(theme => theme.settingsId) };
      }
      if (action === 'check_update' || action === 'prepare_update' || action === 'update_status') {
        return requestClientUpdate(action, context);
      }
    }
    if (action !== 'set' || Object.keys(request).length !== 3) return { state: 'invalid' };
    const before = preferences();
    let write: () => Promise<unknown>;
    switch (setting) {
      case 'theme': {
        const matches = (await themes.getColorThemes()).filter(theme => theme.settingsId === value);
        if (matches.length !== 1 || typeof value !== 'string') return { state: 'invalid' };
        write = () => themes.setColorTheme(matches[0], ConfigurationTarget.USER_LOCAL);
        break;
      }
      case 'font_size':
        if (typeof value !== 'number' || !Number.isInteger(value) || value < 6 || value > 100) return { state: 'invalid' };
        write = () => configuration.updateValue('editor.fontSize', value, ConfigurationTarget.USER_LOCAL);
        break;
      case 'word_wrap':
        if (typeof value !== 'string' || !['on', 'off', 'bounded', 'wordWrapColumn'].includes(value)) return { state: 'invalid' };
        write = () => configuration.updateValue('editor.wordWrap', value, ConfigurationTarget.USER_LOCAL);
        break;
      case 'notifications':
      case 'question_notifications':
      case 'sound':
        if (typeof value !== 'boolean') return { state: 'invalid' };
        const key = setting === 'notifications' ? 'enabled' : setting === 'question_notifications' ? 'questions' : 'sound';
        write = () => updateReplyNotifications(configuration, key, value);
        break;
      default: return { state: 'invalid' };
    }
    const previous = before[setting];
    await context.begin();
    if (profiles.currentProfile.id !== profile.id || preferences()[setting] !== previous) return { state: 'conflict' };
    await write();
    if (profiles.currentProfile.id !== profile.id) return { state: 'unknown' };
    const actual = preferences()[setting];
    return { state: actual === value ? 'applied' : 'not_effective', setting, actual,
      ...((setting === 'notifications' || setting === 'question_notifications' || setting === 'sound') && notificationStatus()) };
  });
}
