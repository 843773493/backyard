import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import { Disposable, MutableDisposable, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { addDisposableListener } from '../../upstream/src/vs/base/browser/dom.js';
import type { IHoverService } from '../../upstream/src/vs/platform/hover/browser/hover.js';
import type { ILayoutService } from '../../upstream/src/vs/platform/layout/browser/layoutService.js';
import { t } from '../../../shared/core/i18n/index.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { watchGatewayManagementTargets } from '../../../web/src/gatewayApi.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { managementDirectoryTargets, managementTargetDisplayName, type ManagementTarget } from './managementTarget.js';
import { workspaceContext } from './workspaceContext.js';
import { appendSearchTrigger, SearchDropdown } from '../controls/searchDropdown.js';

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

const targetKey = (target: ManagementTarget) => JSON.stringify([target.gateway_id, target.gateway_connection_id]);

export class ManagementTargetSelect extends Disposable {
  private readonly trigger: ReturnType<typeof appendSearchTrigger>;
  private readonly menu: SearchDropdown;
  private readonly observation = this._register(new MutableDisposable());
  private current: ManagementTarget | undefined;
  private targets: ManagementTarget[] = [];

  constructor(container: HTMLElement, layout: ILayoutService, hover: IHoverService,
    onSelect: (target: ManagementTarget) => void, private readonly onError: (error: Error) => void) {
    super();
    container.classList.add('management-target-control');
    const label = t('workbench.managementTarget.label');
    this.trigger = appendSearchTrigger(container, label);
    this.menu = this._register(new SearchDropdown(layout));
    this._register(hover.setupDelayedHover(this.trigger.button, () => ({
      content: [this.trigger.text.textContent, this.current?.connection_error].filter(Boolean).join('\n'),
    })));
    this._register(addDisposableListener(this.trigger.button, 'click', () => {
      const current = this.current ?? this.targets[0];
      const items = this.targets.map(target => ({
        id: targetKey(target), label: managementTargetDisplayName(target), description: target.connection_error ?? target.gateway_connection_id,
      }));
      this.menu.toggle(this.trigger.button, {
        label, searchLabel: t('workbench.managementTarget.search'), items, selected: current && targetKey(current),
        onSelect: ({ id }) => {
          const latest = this.targets.find(target => targetKey(target) === id);
          if (latest && this.targets.some(item => item.connection_kind === 'local' && item.gateway_id === workspaceContext.getSnapshot().gatewayId)) onSelect(latest);
          else this.onError(new Error(t('workbench.managementTarget.accessChanged')));
        },
      });
    }));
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
    this.menu.close();
    this.observation.clear();
    this.targets = [];
    this.render();
  }

  setCurrent(target: ManagementTarget | undefined): void {
    this.current = target;
    this.render();
  }

  private render(): void {
    const { button, text } = this.trigger;
    button.disabled = !this.targets.length;
    if (button.disabled) this.menu.close();
    const current = this.current ?? this.targets[0];
    const label = current ? managementTargetDisplayName(current) : t('settings.category.loadingTarget');
    text.textContent = label;
    button.setAttribute('aria-label', `${t('workbench.managementTarget.label')} · ${label}`);
  }
}
