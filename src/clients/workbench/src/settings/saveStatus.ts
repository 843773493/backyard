import { Action } from '../../upstream/src/vs/base/common/actions.js';
import { RunOnceScheduler } from '../../upstream/src/vs/base/common/async.js';
import { Disposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { t } from '../../../shared/core/i18n/index.js';
import type { SourceSettings } from './sources/editor.js';

/** 提交编号在 PUT 前就已持久化，只有写入结束后仍未收到回执才提供查询。 */
export class SaveStatus extends Disposable {
  readonly element = document.createElement('small');
  private source?: SourceSettings;
  private readonly delay = this._register(new RunOnceScheduler(() => {
    if (this.source?.saving) this.show(t('dialogs.saving'), 'saving');
  }, 500));

  constructor() {
    super();
    this.element.className = 'settings-save-status';
    this.element.setAttribute('role', 'status');
    this.element.hidden = true;
  }

  update(source?: SourceSettings, action?: Action, valid = true): void {
    if (this.source !== source) {
      this.delay.cancel();
      this.source = source;
      this.show('');
    }
    if (!source || !action) return;
    const pending = source.unconfirmedSubmission;
    const dirty = source.model.isDirty();
    action.enabled = !source.saving && !source.querying && (!!pending || (dirty && valid && source.document.writable));
    action.label = t(pending ? 'configuration.entities.querySave' : 'configuration.entities.save');
    if (source.saving) {
      if (!this.delay.isScheduled() && this.element.dataset.state !== 'saving') this.delay.schedule();
      return;
    }
    this.delay.cancel();
    const document = source.document;
    if (pending) this.show(t('settings.editor.awaitingConfirmation'), 'warning');
    else if (dirty && source.saveFailed) this.show(t('settings.editor.saveFailed'), 'error');
    else if (dirty) this.show(t('configuration.plan.unsaved'));
    else if ('workspace_id' in document && document.status?.restart_required) this.show(t('configuration.plan.pending'));
    else this.show('');
  }

  private show(text: string, state = ''): void {
    this.element.hidden = !text;
    this.element.dataset.state = state;
    if (this.element.textContent !== text) this.element.textContent = text;
  }
}
