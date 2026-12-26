import { ConfigurationProxyFields, type ChooseProxyCredential } from '../../../../web/src/components/settings/ConfigurationProxyFields.js';
import { definitionObject, definitionValue } from '../../../../web/src/components/settings/configurationDefinition.js';
import { errorSummary } from '../../../../web/src/utils/errorMessage.js';
import type { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import type { SourceSettings } from '../sources/editor.js';

export function networkSettings(source: SourceSettings, check: () => void, notifications: INotificationService, chooseCredential: ChooseProxyCredential) {
  try {
    const draft = source.readDraft(), path = ['network', 'proxy'];
    const local = definitionValue(draft, ['settings', ...path]);
    const inherited = definitionValue(source.document.source_inherited, path);
    return <div className="settings-form-content settings-network-content">
      <ConfigurationProxyFields onChooseCredential={chooseCredential} key={source.resource.toString()}
        local={local === undefined ? undefined : definitionObject(local)}
        inherited={inherited === undefined ? undefined : definitionObject(inherited)}
        disabled={!source.document.writable} allowInherit={typeof draft.extends === 'string'}
        onChange={value => {
          try { check(); source.editPath(path, value); }
          catch (error) { notifications.error(errorSummary(error)); }
        }} />
    </div>;
  } catch (error) {
    return <div className="settings-form-content settings-network-content"><p className="bkyd-error-notice" role="alert">{errorSummary(error)}</p></div>;
  }
}
