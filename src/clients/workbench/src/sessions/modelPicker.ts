import { t } from '../../../shared/core/i18n/index.js';
import { AgentDirectory } from '../../../web/src/api/workspaceDirectories.js';
import { gatewayWorkspaceKey, type WorkspaceRouteOwner } from '../../../web/src/api/workspaceIdentity.js';
import { EMPTY_MODEL_PREFERENCES, modelPlanSearch, updateModelPreference,
  type ModelPickerRequest, type ModelPreferences } from '../../../web/src/state/modelPlanState.js';
import type { ModelPlan } from '../../../web/src/types/backend.js';
import { configuredModelLabel } from '../../../web/src/utils/modelReference.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { Codicon } from '../../upstream/src/vs/base/common/codicons.js';
import { Action } from '../../upstream/src/vs/base/common/actions.js';
import { SearchDropdown, type DropdownContent, type SearchDropdownChoice } from '../controls/searchDropdown.js';
import { ILayoutService } from '../../upstream/src/vs/platform/layout/browser/layoutService.js';
import { IHoverService } from '../../upstream/src/vs/platform/hover/browser/hover.js';
import { AnchorPosition } from '../../upstream/src/vs/base/browser/ui/contextview/contextview.js';
import { Disposable, DisposableStore } from '../../upstream/src/vs/base/common/lifecycle.js';
import { ThemeIcon } from '../../upstream/src/vs/base/common/themables.js';
import { IQuickInputService, type IQuickPickItem } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { IStorageService, StorageScope, StorageTarget } from '../../upstream/src/vs/platform/storage/common/storage.js';
import { createManagementTargetLifecycle } from '../workspace/managementTarget.js';
import { workspaceContext } from '../workspace/workspaceContext.js';

interface PlanPick extends IQuickPickItem { choice: Choice }
type Choice = { action: 'select'; id: string } | { action: 'manage' | 'retry'; id: string };
type PlanChoice = SearchDropdownChoice & { plan: ModelPlan };

function planHover(document: Document, plan: ModelPlan): HTMLElement {
  const content = document.createElement('div');
  content.style.width = '248px';
  content.style.maxWidth = '100%';
  content.style.overflowWrap = 'anywhere';
  content.style.boxSizing = 'border-box';
  const title = document.createElement('strong');
  title.textContent = plan.name;
  content.append(title);
  const appendModels = (label: string, models: readonly ModelPlan['primary'][]) => {
    const section = document.createElement('div');
    section.style.marginTop = '6px';
    const heading = document.createElement('strong');
    heading.textContent = label;
    section.append(heading);
    for (const model of models) {
      const row = document.createElement('div');
      row.textContent = configuredModelLabel(model);
      section.append(row);
    }
    content.append(section);
  };
  appendModels(t('configuration.entities.primaryModel'), [plan.primary]);
  if (plan.fallbacks.length) appendModels(t('configuration.entities.fallbackModels'), plan.fallbacks);
  return content;
}

export class ComposerModelPicker extends Disposable {
  private current?: { hide(restoreFocus?: boolean): void };
  private readonly dropdown: SearchDropdown;

  constructor(@IQuickInputService private readonly quick: IQuickInputService,
    @IStorageService private readonly storage: IStorageService,
    @ILayoutService layout: ILayoutService, @IHoverService hover: IHoverService) {
    super();
    this.dropdown = this._register(new SearchDropdown(layout, hover));
  }

  async show({ gatewayId, workspaceId, gatewayConnectionId }: WorkspaceRouteOwner, request: ModelPickerRequest): Promise<void> {
    await workspaceContext.ensureReady();
    const anchor = request.anchor;
    if (this._store.isDisposed || anchor && !anchor.checkVisibility()) throw new Error(t('composer.model.sourceGone'));
    if (anchor && this.dropdown.close(anchor)) {
      anchor.focus({ preventScroll: true });
      return;
    }
    this.hide();
    const key = 'backyard.modelPlanPicker.' + gatewayWorkspaceKey({ gatewayId, workspaceId });
    const agentDirectory = AgentDirectory.forWorkspace(0, {
      gateway_id: gatewayId, workspace_id: workspaceId, gateway_connection_id: gatewayConnectionId,
    });
    const lifetime = createManagementTargetLifecycle(t('composer.model.sourceGone'));
    const bindings = new DisposableStore();
    const picker = anchor ? undefined : this.quick.createQuickPick<PlanPick>();
    let open = true, showHidden = false, submitting = false;
    let update: ((content: DropdownContent<PlanChoice>, preserveScroll?: boolean) => void) | undefined;
    let selectionError: string | undefined;
    let finish!: () => void;
    const current = this.current = { hide: (restoreFocus?: boolean) => {
      if (!open) return;
      if (picker) picker.hide();
      else {
        this.dropdown.close(anchor);
        if (restoreFocus && anchor?.isConnected) anchor.focus({ preventScroll: true });
      }
    } };
    const load = () => this.storage.getObject<ModelPreferences>(key, StorageScope.WORKSPACE, EMPTY_MODEL_PREFERENCES);
    const save = (id: string, action: 'favorite' | 'hide' | 'use') => {
      lifetime.check();
      this.storage.store(key, updateModelPreference(load(), id, action), StorageScope.WORKSPACE, StorageTarget.MACHINE);
    };
    const changePreference = (id: string, action: 'favorite' | 'hide') => {
      try {
        save(id, action);
        current.hide(true);
      } catch (error) {
        selectionError = errorMessage(error);
        render();
      }
    };
    const toggle = bindings.add(new Action('hidden', t('composer.model.showHidden'), ThemeIcon.asClassName(Codicon.eye), true, async () => {
      showHidden = !showHidden;
      toggle.label = t(showHidden ? 'composer.model.hideHidden' : 'composer.model.showHidden');
      render();
    }));
    const manage = { action: 'manage', id: 'manage' } as const;
    const agentDefault = (agents = agentDirectory.getSnapshot().value) =>
      agents?.find(agent => agent.agent_id === request.agentId)?.default_model_plan_id;
    const choose = async (choice: Choice) => {
      if (!open || submitting) return;
      if (choice.action === 'retry') { selectionError = undefined; await request.directory.refresh(); return; }
      if (choice.action === 'manage') { current.hide(); request.onManage?.(); return; }
      if (choice.id === request.currentPlanId) { current.hide(true); return; }
      if (!request.directory.getSnapshot().value?.plans.some(plan => plan.model_plan_id === choice.id)) return;
      submitting = true;
      selectionError = undefined;
      render();
      try {
        lifetime.check();
        const planId = choice.id === agentDefault() ? null : choice.id;
        await request.onSelect(planId);
        if (planId !== null) save(planId, 'use');
        current.hide(true);
      } catch (error) {
        selectionError = errorMessage(error);
      } finally {
        submitting = false;
        if (open) render();
      }
    };
    const manageAction = request.onManage && bindings.add(new Action(
      'manage', t('composer.plan.manage'), ThemeIcon.asClassName(Codicon.gear), true, () => choose(manage),
    ));
    const render = () => {
      if (!open) return;
      const { value, error, loading } = request.directory.getSnapshot();
      const { value: agents, error: agentsError } = agentDirectory.getSnapshot();
      const agentsLoading = !agents && !agentsError;
      const defaultId = agentDefault(agents);
      const planLabel = (plan: ModelPlan) => plan.model_plan_id === defaultId ? t('composer.plan.default') : plan.name;
      const preferences = load();
      const catalog = agentsLoading ? [] : value?.plans ?? [];
      const defaultPlan = catalog.find(plan => plan.model_plan_id === defaultId);
      const plans = catalog.filter(plan => plan.model_plan_id !== defaultId
        && (showHidden || plan.model_plan_id === request.currentPlanId || !preferences.hidden.includes(plan.model_plan_id)));
      if (defaultPlan) plans.unshift(defaultPlan);
      const problem = selectionError ?? (error ? errorMessage(error) : undefined);
      const retry: Choice = { action: 'retry', id: 'retry' };
      if (picker) {
        const active = picker.activeItems[0]?.id;
        picker.busy = loading || agentsLoading || submitting;
        picker.validationMessage = problem;
        picker.buttons = [{ iconClass: ThemeIcon.asClassName(Codicon.eye), tooltip: toggle.label }];
        picker.items = [
          ...plans.map(plan => ({ id: plan.model_plan_id, label: planLabel(plan), description: configuredModelLabel(plan.primary),
            detail: [plan.name !== planLabel(plan) ? plan.name : undefined, plan.primary.model,
              ...plan.fallbacks.map(configuredModelLabel)].filter(Boolean).join(' · '), choice: { action: 'select', id: plan.model_plan_id } as const,
            iconClass: ThemeIcon.asClassName(plan.model_plan_id === request.currentPlanId ? Codicon.check : Codicon.blank) })),
          ...(error ? [{ id: 'retry', label: t('composer.plan.retry'), choice: retry }] : []),
          ...(manageAction ? [{ id: manage.id, label: manageAction.label, choice: manage }] : []),
        ];
        const focused = picker.items.find(item => item.id === active);
        if (focused) picker.activeItems = [focused];
        return;
      }
      const rows = plans.map((plan): PlanChoice => ({
        id: plan.model_plan_id, label: planLabel(plan), plan,
        description: configuredModelLabel(plan.primary), disabled: submitting,
      }));
      const content = {
        items: rows,
        selected: request.currentPlanId ?? undefined,
        message: problem ?? (plans.length ? undefined : t(loading || agentsLoading ? 'composer.model.loading' : 'composer.plan.empty')),
        actions: [
          { label: toggle.label, run: () => void toggle.run() },
          ...(error ? [{ label: t('composer.plan.retry'), run: () => void choose(retry) }] : []),
          ...(manageAction ? [{ label: manageAction.label, run: () => void choose(manage) }] : []),
        ],
      };
      if (update) { update(content, true); return; }
      if (!anchor) return;
      update = this.dropdown.toggle<PlanChoice>(anchor, {
        ...content, label: t('composer.plan.search'), searchLabel: t('composer.plan.search'),
        width: 246, position: AnchorPosition.ABOVE, focusSelected: true,
        searchText: row => modelPlanSearch(row.plan),
        keepOpen: () => true,
        onSelect: row => void choose({ action: 'select', id: row.id }),
        hover: ({ id, plan, disabled }) => {
          if (disabled) return undefined;
          const currentPreferences = load();
          const favorite = currentPreferences.favorites.includes(id);
          const hidden = currentPreferences.hidden.includes(id);
          return {
            content: planHover(anchor.ownerDocument, plan),
            actions: [
              { commandId: 'backyard.modelPlan.favorite', label: t(favorite ? 'composer.model.unfavorite' : 'composer.model.favorite'),
                iconClass: ThemeIcon.asClassName(favorite ? Codicon.starFull : Codicon.starEmpty), run: () => changePreference(id, 'favorite') },
              ...(id !== agentDefault() ? [{ commandId: 'backyard.modelPlan.hide', label: t(hidden ? 'composer.model.unhide' : 'composer.model.hide'),
                iconClass: ThemeIcon.asClassName(hidden ? Codicon.eye : Codicon.eyeClosed), run: () => changePreference(id, 'hide') }] : []),
            ],
          };
        },
        onHide: () => { open = false; finish(); },
      });
    };

    try {
      await new Promise<void>(resolve => {
        finish = resolve;
        bindings.add(lifetime.token.onCancellationRequested(() => current.hide()));
        bindings.add(this.storage.onDidChangeValue(StorageScope.WORKSPACE, key, bindings)(render));
        if (picker) {
          picker.title = picker.placeholder = t('composer.plan.search');
          picker.matchOnDescription = picker.matchOnDetail = true;
          picker.sortByLabel = false;
          picker.keepScrollPosition = true;
          bindings.add(picker.onDidHide(() => { open = false; finish(); }));
          bindings.add(picker.onDidTriggerButton(() => { void toggle.run(); }));
          bindings.add(picker.onDidAccept(() => {
            const item = picker.selectedItems[0];
            if (item) void choose(item.choice);
          }));
          picker.show();
        }
        bindings.add({ dispose: agentDirectory.subscribe(render) });
        bindings.add({ dispose: request.directory.subscribe(render) });
        render();
      });
    } finally {
      bindings.dispose();
      picker?.dispose();
      lifetime.dispose();
      if (this.current === current) this.current = undefined;
    }
  }

  hide(): void { this.current?.hide(); }
  override dispose(): void { this.hide(); super.dispose(); }
}
