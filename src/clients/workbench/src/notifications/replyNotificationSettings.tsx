import { useEffect, useState } from 'react';
import type { IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import type { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { t } from '../../../shared/core/i18n/index.js';
import { openWindowsNotificationSettings, questionNotificationsSetting, readReplyNotifications, replyNotificationAvailability, replyNotificationsSetting,
  requestReplyNotificationPermission, updateReplyNotifications } from './replyNotifications.js';

export function ReplyNotificationSettings({ configuration, notifications }: {
  configuration: IConfigurationService;
  notifications: INotificationService;
}) {
  const [settings, setSettings] = useState(() => readReplyNotifications(configuration));
  const [availability, setAvailability] = useState(replyNotificationAvailability);

  useEffect(() => {
    const refresh = () => setAvailability(replyNotificationAvailability());
    const window = globalThis.window;
    const subscription = configuration.onDidChangeConfiguration(event => {
      if (event.affectsConfiguration(replyNotificationsSetting) || event.affectsConfiguration(questionNotificationsSetting)) {
        setSettings(readReplyNotifications(configuration));
      }
    });
    window.addEventListener('focus', refresh);
    return () => { subscription.dispose(); window.removeEventListener('focus', refresh); };
  }, [configuration]);

  function change(key: keyof typeof settings, value: boolean) {
    void updateReplyNotifications(configuration, key, value).catch(error => notifications.error(error));
  }

  return <div className="settings-form-content">
    <p>{t('settings.notifications.description')}</p>
    <p><label><input type="checkbox" checked={settings.enabled}
      onChange={event => change('enabled', event.currentTarget.checked)} /> {t('settings.notifications.enabled')}</label></p>
    <p><label><input type="checkbox" checked={settings.questions}
      onChange={event => change('questions', event.currentTarget.checked)} /> {t('settings.notifications.questions')}</label></p>
    <p><label><input type="checkbox" checked={settings.sound} disabled={!settings.enabled && !settings.questions}
      onChange={event => change('sound', event.currentTarget.checked)} /> {t('settings.notifications.sound')}</label></p>
    {openWindowsNotificationSettings && <>
      <p>{t('settings.notifications.windowsHint')}</p>
      <button data-user-only="" type="button" className="settings-management-form-button"
        onClick={() => void openWindowsNotificationSettings?.().catch(error => notifications.error(error))}>
        {t('settings.notifications.windowsSettings')}
      </button>
    </>}
    {availability !== 'native' && <p role="status">{t(`settings.notifications.permission.${availability}`)}</p>}
    {availability === 'default' && <button data-user-only="" type="button" className="settings-management-form-button"
      onClick={() => void requestReplyNotificationPermission()
        .then(() => setAvailability(replyNotificationAvailability()), error => notifications.error(error))}>
      {t('settings.notifications.requestPermission')}
    </button>}
  </div>;
}
