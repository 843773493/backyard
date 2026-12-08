import { SelectBox } from '../../upstream/src/vs/base/browser/ui/selectBox/selectBox.js';
import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import { Disposable, MutableDisposable, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import type { IContextViewService } from '../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { defaultSelectBoxStyles } from '../../upstream/src/vs/platform/theme/browser/defaultStyles.js';
import { t } from '../../../shared/core/i18n/index.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { watchGatewayManagementTargets } from '../../../web/src/gatewayApi.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { managementDirectoryTargets, managementTargetDisplayName, type ManagementTarget } from './managementTarget.js';
import { workspaceContext } from './workspaceContext.js';
import './managementTarget.css';

type Directory = { targets: ManagementTarget[] } | { error: unknown };
const directoryChanged = new Emitter<Directory>();
let directory: Directory = { targets: [] };
let watch: AbortController | undefined;

/** 同一窗口的选择器共用 Gateway 目录观察，不各自轮询。 */
function observeDirectory(accept: (value: Directory) => void) {
  const listener = directoryChanged.event(accept);
  accept(directory);
  if (!watch) {
    const controller = watch = new AbortController();
    const publish = (next: Directory) => {
      directory = next;
      directoryChanged.fire(next);
    };
    const release = onGatewayTokenInvalidated(0, () => publish({ targets: [] }));
    controller.signal.addEventListener('abort', release, { once: true });
    void watchGatewayManagementTargets(0, snapshot => {
      if (!controller.signal.aborted) publish({ targets: managementDirectoryTargets(snapshot) });
    }, controller.signal).catch(error => {
      if (!controller.signal.aborted) publish({ error });
    });
  }
  return toDisposable(() => {
    listener.dispose();
    if (!directoryChanged.hasListeners()) {
      watch?.abort();
      watch = undefined;
      directory = { targets: [] };
    }
  });
}

const sameTarget = (a: ManagementTarget, b: ManagementTarget) =>
  a.gateway_id === b.gateway_id && a.gateway_connection_id === b.gateway_connection_id;

export class ManagementTargetSelect extends Disposable {
  private readonly select: SelectBox;
  private readonly element: HTMLSelectElement;
  private readonly observation = this._register(new MutableDisposable());
  private current: ManagementTarget | undefined;
  private targets: ManagementTarget[] = [];
  private displayed: ManagementTarget[] = [];

  constructor(container: HTMLElement, contextView: IContextViewService,
    onSelect: (target: ManagementTarget) => void, private readonly onError: (error: Error) => void) {
    super();
    container.classList.add('management-target-control');
    this.select = this._register(new SelectBox([], 0, contextView, defaultSelectBoxStyles, {
      ariaLabel: t('workbench.managementTarget.label'), useCustomDrawn: true, hideDisabledOptions: true, showOptionDescriptionHovers: true,
    }));
    this.select.render(container);
    this.element = container.querySelector('select')!;
    this._register(this.select.onDidSelect(({ index }) => {
      // 展开时保留显示索引，提交按身份重新核对最新目录，不能误选更新后占据相同位置的目标。
      const shown = this.displayed[index];
      const target = shown && this.targets.find(candidate => sameTarget(shown, candidate));
      if (target && this.targets.some(item => item.connection_kind === 'local' && item.gateway_id === workspaceContext.getSnapshot().gatewayId)) onSelect(target);
      else this.onError(new Error(t('workbench.managementTarget.accessChanged')));
      this.render();
    }));
    const observer = new MutationObserver(() => this.render());
    observer.observe(this.element, { attributes: true, attributeFilter: ['aria-expanded'] });
    this._register(toDisposable(() => observer.disconnect()));
    this.render();
  }

  start(onDirectory?: (targets: ManagementTarget[]) => void): void {
    if (this.observation.value) return;
    this.observation.value = observeDirectory(value => {
      this.targets = 'targets' in value ? value.targets : [];
      onDirectory?.(this.targets);
      this.render();
      if ('error' in value) this.onError(value.error instanceof Error ? value.error : new Error(errorMessage(value.error)));
    });
  }

  stop(): void {
    this.observation.clear();
    this.targets = [];
    this.render();
  }

  setCurrent(target: ManagementTarget | undefined): void {
    this.current = target;
    this.render();
  }

  private render(): void {
    this.select.setEnabled(this.targets.length > 0);
    if (this.element.getAttribute('aria-expanded') === 'true') return;
    const current = this.current;
    const index = current ? this.targets.findIndex(target => sameTarget(current, target)) : 0;
    const missing = current && index === -1;
    this.displayed = missing ? [current, ...this.targets] : this.targets;
    this.select.setOptions(this.displayed.length ? this.displayed.map((target, position) => ({
      text: managementTargetDisplayName(target),
      description: target.connection_error ?? target.gateway_connection_id,
      isDisabled: Boolean(missing) && position === 0,
    })) : [{ text: t('settings.category.loadingTarget'), isDisabled: true }], Math.max(0, index));
    const selected = this.displayed[Math.max(0, index)];
    const label = t('workbench.managementTarget.label');
    this.select.setAriaLabel(selected ? `${label} · ${managementTargetDisplayName(selected)}` : label);
  }
}
