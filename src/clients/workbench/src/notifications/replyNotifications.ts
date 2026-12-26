import { mainWindow } from '../../upstream/src/vs/base/browser/window.js';
import { getWindows } from '../../upstream/src/vs/base/browser/dom.js';
import { DisposableStore, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { Registry } from '../../upstream/src/vs/platform/registry/common/platform.js';
import { ConfigurationTarget, type IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { ConfigurationScope, Extensions, type IConfigurationRegistry } from '../../upstream/src/vs/platform/configuration/common/configurationRegistry.js';
import type { ILogService } from '../../upstream/src/vs/platform/log/common/log.js';
import { Sequencer } from '../../upstream/src/vs/base/common/async.js';
import { formatNumber, t } from '../../../shared/core/i18n/index.js';
import { threadAttention } from '../sessions/threadAttention.js';

export const replyNotificationsSetting = 'backyard.notifications.newReply';
const defaults = { enabled: true, sound: true };
type Preferences = typeof defaults;

Registry.as<IConfigurationRegistry>(Extensions.Configuration).registerConfiguration({
  id: 'backyard.notifications', title: t('settings.notifications.title'),
  properties: {
    [replyNotificationsSetting]: {
      type: 'object', scope: ConfigurationScope.MACHINE, additionalProperties: false,
      default: defaults, description: t('settings.notifications.description'),
      properties: {
        enabled: { type: 'boolean', default: defaults.enabled, description: t('settings.notifications.enabled') },
        sound: { type: 'boolean', default: defaults.sound, description: t('settings.notifications.sound') },
      },
    },
  },
});

const writes = new Sequencer();

export function readReplyNotifications(configuration: IConfigurationService): Preferences {
  const value = configuration.inspect<Partial<Preferences>>(replyNotificationsSetting).userLocalValue;
  return {
    enabled: typeof value?.enabled === 'boolean' ? value.enabled : defaults.enabled,
    sound: typeof value?.sound === 'boolean' ? value.sound : defaults.sound,
  };
}

export function updateReplyNotifications(configuration: IConfigurationService, key: keyof Preferences, value: boolean): Promise<void> {
  return writes.queue(() => {
    const previous = configuration.inspect<Partial<Preferences>>(replyNotificationsSetting).userLocalValue;
    return configuration.updateValue(replyNotificationsSetting, { ...previous, [key]: value }, ConfigurationTarget.USER_LOCAL);
  });
}

interface DesktopAttentionBridge {
  setUnreadSessions(count: number, description: string): void;
  notifyUnreadSession?(title: string, body: string, sound: boolean): void;
  openWindowsNotificationSettings?(): Promise<void>;
}
const desktop = (mainWindow as Window & { backyardThreadAttention?: DesktopAttentionBridge }).backyardThreadAttention;
export const openWindowsNotificationSettings = desktop?.openWindowsNotificationSettings;

export function replyNotificationAvailability(): 'native' | 'nativeUnavailable' | 'unavailable' | NotificationPermission {
  if (desktop) return desktop.notifyUnreadSession ? 'native' : 'nativeUnavailable';
  return mainWindow.isSecureContext && typeof Notification !== 'undefined' ? Notification.permission : 'unavailable';
}

export async function requestReplyNotificationPermission(): Promise<void> {
  if (replyNotificationAvailability() === 'default') await Notification.requestPermission();
}

export function observeReplyNotifications(
  configuration: IConfigurationService, log: ILogService, titleForThread: (key: string) => string | undefined,
): DisposableStore {
  const subscriptions = new DisposableStore();
  if (desktop) {
    let publishedCount = 0;
    const publish = () => {
      const count = threadAttention.activity().unread.size;
      if (count === publishedCount) return;
      desktop.setUnreadSessions(count, count ? t('navigation.activity.unreadCount', formatNumber(count)) : '');
      publishedCount = count;
    };
    subscriptions.add(toDisposable(threadAttention.subscribe(publish)));
    publish();
  }

  subscriptions.add(threadAttention.onDidSessionBecomeUnread(({ key, title: sessionTitle }) => {
    const { enabled, sound } = readReplyNotifications(configuration);
    if (!enabled) return;
    const body = titleForThread(key) ?? sessionTitle;
    if (!body) return;
    const title = t('navigation.activity.replyReady');
    if (desktop) {
      desktop.notifyUnreadSession?.(title, body, sound);
      return;
    }
    if (replyNotificationAvailability() !== 'granted' || Array.from(getWindows()).some(({ window }) =>
      window.document.visibilityState === 'visible' && window.document.hasFocus())) return;

    try {
      const icon = mainWindow.document.querySelector<HTMLLinkElement>('link[rel="icon"]')?.href;
      const notification = new Notification(title, { body, icon, silent: !sound });
      notification.onclick = () => { mainWindow.focus(); notification.close(); };
      notification.onerror = () => log.warn(t('settings.notifications.deliveryFailed'));
    } catch (error) {
      log.warn(t('settings.notifications.deliveryFailed'), error);
    }
  }));
  return subscriptions;
}
