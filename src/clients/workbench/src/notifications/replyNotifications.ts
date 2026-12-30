import { mainWindow } from '../../upstream/src/vs/base/browser/window.js';
import { getWindows } from '../../upstream/src/vs/base/browser/dom.js';
import { DisposableStore, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { Registry } from '../../upstream/src/vs/platform/registry/common/platform.js';
import { ConfigurationTarget, type IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { ConfigurationScope, Extensions, type IConfigurationRegistry } from '../../upstream/src/vs/platform/configuration/common/configurationRegistry.js';
import type { ILogService } from '../../upstream/src/vs/platform/log/common/log.js';
import { Sequencer } from '../../upstream/src/vs/base/common/async.js';
import { LRUCache } from '../../upstream/src/vs/base/common/map.js';
import { formatNumber, t } from '../../../shared/core/i18n/index.js';
import { threadAttention, type ThreadNotification } from '../sessions/threadAttention.js';

export const replyNotificationsSetting = 'backyard.notifications.newReply';
export const questionNotificationsSetting = 'backyard.notifications.newQuestion';
const defaults = { enabled: true, sound: true };
type Preferences = typeof defaults & { questions: boolean };

Registry.as<IConfigurationRegistry>(Extensions.Configuration).registerConfiguration({
  id: 'backyard.notifications', title: t('settings.notifications.title'),
  properties: {
    [questionNotificationsSetting]: {
      type: 'boolean', scope: ConfigurationScope.MACHINE, default: true, description: t('settings.notifications.questions'),
    },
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
  const questions = configuration.inspect<boolean>(questionNotificationsSetting).userLocalValue;
  return {
    questions: typeof questions === 'boolean' ? questions : true,
    enabled: typeof value?.enabled === 'boolean' ? value.enabled : defaults.enabled,
    sound: typeof value?.sound === 'boolean' ? value.sound : defaults.sound,
  };
}

export function updateReplyNotifications(configuration: IConfigurationService, key: keyof Preferences, value: boolean | undefined,
  valid?: () => boolean): Promise<void> {
  return writes.queue(() => {
    if (valid && !valid()) return Promise.resolve();
    if (key === 'questions') return configuration.updateValue(questionNotificationsSetting, value, ConfigurationTarget.USER_LOCAL);
    const previous = configuration.inspect<Partial<Preferences>>(replyNotificationsSetting).userLocalValue;
    const next = { ...previous, [key]: value };
    if (value === undefined) delete next[key];
    return configuration.updateValue(replyNotificationsSetting, Object.keys(next).length ? next : undefined, ConfigurationTarget.USER_LOCAL);
  });
}

interface DesktopAttentionBridge {
  setUnreadSessions(count: number, description: string): Promise<boolean>;
  notifyUnreadSession?(title: string, body: string, sound: boolean, onClick: () => void): void;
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
  openOnClick: (event: ThreadNotification, title: string) => () => void,
): DisposableStore {
  const subscriptions = new DisposableStore();
  if (desktop) {
    let publishedCount: number | undefined;
    const updates = new Sequencer();
    const publish = () => {
      const count = threadAttention.activity().unread.size;
      void updates.queue(async () => {
        if (subscriptions.isDisposed || count === publishedCount) return;
        if (await desktop.setUnreadSessions(count, count ? t('navigation.activity.unreadCount', formatNumber(count)) : '')) {
          publishedCount = count;
        }
      }).catch(error => log.error('同步会话徽标失败', error));
    };
    subscriptions.add(toDisposable(threadAttention.subscribe(publish)));
    publish();
  }

  // 活动游标处理单路重连。多条连接可能同时观察同一工作区，按稳定身份合并。
  const delivered = new LRUCache<string, boolean>(256);
  const lastQuestion = new LRUCache<string, number>(128);
  subscriptions.add(threadAttention.onDidNotify(event => {
    const { enabled, questions, sound } = readReplyNotifications(configuration);
    const question = event.kind === 'question';
    if (question ? !questions : !enabled) return;
    if (!desktop && (replyNotificationAvailability() !== 'granted' || Array.from(getWindows()).some(({ window }) =>
      window.document.visibilityState === 'visible' && window.document.hasFocus()))) return;
    const body = titleForThread(event.key) ?? event.title;
    if (!body) return;
    if (question) {
      const id = JSON.stringify([event.key, event.eventId]);
      if (delivered.has(id)) return;
      delivered.set(id, true);
      const now = performance.now();
      const last = lastQuestion.get(event.key);
      if (last !== undefined && now - last < 3000) return;
      lastQuestion.set(event.key, now);
    }
    const title = t(question ? 'navigation.activity.questionCreated' : 'navigation.activity.replyReady');
    const open = openOnClick(event, body);
    if (desktop) {
      desktop.notifyUnreadSession?.(title, body, sound, open);
      return;
    }

    try {
      const icon = mainWindow.document.querySelector<HTMLLinkElement>('link[rel="icon"]')?.href;
      const notification = new Notification(title, { body, icon, silent: !sound, tag: event.kind + ':' + event.key });
      notification.onclick = () => { mainWindow.focus(); notification.close(); open(); };
      notification.onerror = () => log.warn(t('settings.notifications.deliveryFailed'));
    } catch (error) {
      log.warn(t('settings.notifications.deliveryFailed'), error);
    }
  }));
  return subscriptions;
}
