import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { IWorkbenchThemeService } from '../../upstream/src/vs/workbench/services/themes/common/workbenchThemeService.js';
import { IUserDataProfileService } from '../../upstream/src/vs/workbench/services/userDataProfile/common/userDataProfile.js';
import { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { registerWorkbenchUi } from '../settings/workbenchUi.js';
import { registerWorkbenchSettings } from '../settings/clientActions.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { updateBridge } from '../host/code-oss/installedUpdateBridge.js';
import { observeClientActions } from "../../../web/src/api/clientActions.js";
import { Action2, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { ContextKeyExpr } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { KeyCode, KeyMod } from '../../upstream/src/vs/base/common/keyCodes.js';
import { EditorContextKeys } from '../../upstream/src/vs/editor/common/editorContextKeys.js';
import { KeybindingWeight } from '../../upstream/src/vs/platform/keybinding/common/keybindingsRegistry.js';
import actionTitles from '../../../shared/core/i18n/actionTitles.en.json';
import { IInstantiationService, type ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { t } from '../../../shared/core/i18n/index.js';
import { Registry } from '../../upstream/src/vs/platform/registry/common/platform.js';
import { SyncDescriptor } from '../../upstream/src/vs/platform/instantiation/common/descriptors.js';
import { EditorPaneDescriptor, IEditorPaneRegistry } from '../../upstream/src/vs/workbench/browser/editor.js';
import { EditorExtensions, IEditorFactoryRegistry } from '../../upstream/src/vs/workbench/common/editor.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { threadOpenOptions, ThreadInput, ThreadSerializer, UnavailableThreadInput } from './threadInput.js';
import { ThreadPane } from './threadPane.js';
import { Disposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import { IEditorResolverService, RegisteredEditorPriority } from '../../upstream/src/vs/workbench/services/editor/common/editorResolverService.js';
import { ThreadOutlineCreator } from '../search/threadOutline.js';
import { addDisposableListener, getActiveDocument, getWindows, onDidRegisterWindow, type IRegisteredCodeWindow } from '../../upstream/src/vs/base/browser/dom.js';
import { IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { EditorsOrder, GroupModelChangeKind } from '../../upstream/src/vs/workbench/common/editor.js';
import { ILogService } from '../../upstream/src/vs/platform/log/common/log.js';
import { gatewayWorkspaceKey, workspaceRequestKey, workspaceRequestTargetFromKey } from '../../../web/src/api/workspaceIdentity.js';
import { observeWorkspaceSessionActivity } from '../../../web/src/hooks/workspace/useWorkspaceSessionActivity.js';
import { readWorkspaceObservationState, subscribeWorkspaceObservation } from '../../../web/src/hooks/workspace/workspaceObservationLifecycle.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { threadAttention } from './threadAttention.js';
import { observeReplyNotifications } from '../notifications/replyNotifications.js';
import './threadCacheActions.js';

Registry.as<IEditorPaneRegistry>(EditorExtensions.EditorPane).registerEditorPane(
  EditorPaneDescriptor.create(ThreadPane, ThreadPane.ID, 'Thread'), [new SyncDescriptor(ThreadInput), new SyncDescriptor(UnavailableThreadInput)],
);
Registry.as<IEditorFactoryRegistry>(EditorExtensions.EditorFactory).registerEditorSerializer(ThreadInput.ID, ThreadSerializer);

/** 通过原版解析器恢复关闭、历史导航及拖拽产生的资源输入。 */
class ThreadEditorContribution extends Disposable {
  constructor(@IEditorResolverService resolver: IEditorResolverService) {
    super();
    this._register(resolver.registerEditor('*', {
      id: ThreadInput.ID, label: 'Thread', priority: RegisteredEditorPriority.exclusive,
    }, {
      canSupportResource: resource => resource.scheme === 'backyard-thread',
    }, {
      createEditorInput: input => {
        const editor = ThreadInput.fromResource(input.resource, input.label, input.options?.viewState);
        return { editor, options: input.options };
      },
    }));
  }
}
registerWorkbenchContribution2('backyard.threadEditor', ThreadEditorContribution, WorkbenchPhase.BlockRestore);
registerWorkbenchContribution2('backyard.threadOutline', ThreadOutlineCreator, WorkbenchPhase.BlockRestore);

/** 工作区活动包含未打开的 Thread。打开的 Tab 另订阅准确的执行与留言摘要。 */
class ThreadAttentionContribution extends Disposable {
  constructor(@IEditorService editors: IEditorService, @ILogService log: ILogService,
    @IConfigurationService configuration: IConfigurationService, @IWorkbenchThemeService themes: IWorkbenchThemeService,
    @IUserDataProfileService profiles: IUserDataProfileService, @INotificationService notifications: INotificationService,
    @ICommandService commands: ICommandService, @IInstantiationService instantiation: IInstantiationService) {
    super();
    this._register(toDisposable(registerWorkbenchUi(instantiation, configuration, notifications, commands)));
    this._register(toDisposable(registerWorkbenchSettings(configuration, themes, profiles)));
    const observations = new Map<string, { editor: ThreadInput; route: string; stop: () => void }>();
    let stopActions: (() => void) | undefined;
    const subscribeActions = () => {
      stopActions?.();
      const browser = /Edg\//.test(navigator.userAgent) ? 'Edge'
        : /Chrome\//.test(navigator.userAgent) ? 'Chrome' : /Firefox\//.test(navigator.userAgent) ? 'Firefox' : '';
      const native = Boolean(updateBridge()) || /Electron\//.test(navigator.userAgent);
      stopActions = observeClientActions(0, {
        platform: navigator.platform || 'unknown', host: native ? 'electron' : 'web',
        profile: profiles.currentProfile.name, capabilities: ['settings', 'ui'], browser: native ? '' : browser,
      }, error => log.error('[客户端操作]', error));
    };
    subscribeActions();
    this._register(toDisposable(() => stopActions?.()));
    this._register(toDisposable(onGatewayTokenInvalidated(0, reason => {
      if (reason !== 'refresh') subscribeActions();
    })));
    const activityStops = new Map<string, () => void>();
    const watching = () => {
      const active = editors.activeEditor;
      const document = getActiveDocument();
      return document.visibilityState === 'visible' && document.hasFocus() && active instanceof ThreadInput ? active.owner : undefined;
    };
    let profileGeneration = 0;
    this._register(observeReplyNotifications(configuration, log, key => observations.get(key)?.editor.getName(), (event, title) => {
      const target = workspaceRequestTargetFromKey(event.route);
      const owner = { ...ThreadInput.ownerFromResource(URI.parse(event.key)), title, workspaceKey: gatewayWorkspaceKey(target),
        gatewayConnectionId: target.gateway_connection_id };
      const binding = ThreadInput.currentBinding(owner);
      const entry = workspaceContext.getSnapshot().gatewayId;
      const generation = profileGeneration;
      return () => {
        if (generation !== profileGeneration || entry !== workspaceContext.getSnapshot().gatewayId
          || (owner.gatewayConnectionId && (!binding || ThreadInput.currentBinding(owner)?.registrationId !== binding.registrationId))) {
          notifications.error(t('quickAccess.resource.identityChanged'));
          return;
        }
        const existing = observations.get(event.key);
        const input = existing?.route === event.route ? existing.editor : new ThreadInput(owner, binding);
        void editors.openEditor(input, threadOpenOptions(existing?.route === event.route ? undefined : owner.gatewayConnectionId,
          { pinned: true, revealIfOpened: true })).then(pane => {
          if (generation !== profileGeneration) return;
          const opened = pane instanceof ThreadPane ? pane.threadTarget : undefined;
          if (!opened || opened.input.resource.toString() !== event.key || workspaceRequestKey(opened.input.owner) !== event.route) {
            throw new Error(t('quickAccess.resource.identityChanged'));
          }
          threadAttention.acknowledge(opened.input.owner);
          if (event.kind === 'question') opened.conversation.revealQuestions();
        }).catch(error => notifications.error(error));
      };
    }));
    const sync = () => {
      const readyWorkspaces = workspaceContext.getSnapshot().workspaces.filter(workspace => workspace.status === 'ready');
      const ready = new Set(readyWorkspaces.map(gatewayWorkspaceKey));
      const routes = new Set(readyWorkspaces.map(workspaceRequestKey));
      const open = new Map<string, ThreadInput>();
      const tabs = new Set<string>();
      for (const { editor } of editors.getEditors(EditorsOrder.SEQUENTIAL)) {
        if (editor instanceof ThreadInput) {
          const key = editor.resource.toString();
          tabs.add(key);
          if (!editor.connectionCurrent) continue;
          if (!open.has(key) || (editor.owner.gatewayConnectionId && editor === editors.activeEditor)) open.set(key, editor);
          if (editor.owner.gatewayConnectionId) routes.add(workspaceRequestKey(editor.owner));
        }
      }
      for (const [route, stop] of activityStops) {
        if (routes.has(route)) continue;
        stop();
        activityStops.delete(route);
      }
      for (const route of routes) {
        if (activityStops.has(route)) continue;
        const target = workspaceRequestTargetFromKey(route);
        const workspaceKey = gatewayWorkspaceKey(target);
        let release: (() => void) | undefined;
        const stop = () => {
          release?.();
          release = undefined;
          threadAttention.clearActivity(route);
        };
        const observe = () => {
          if (readWorkspaceObservationState(workspaceKey).paused) {
            stop();
            return;
          }
          release ??= observeWorkspaceSessionActivity(0, target, {
            reset: () => threadAttention.clearActivity(route),
            status: message => log.warn('[工作区会话活动]', route, message),
            activeThread(thread) {
              const key = ThreadInput.resourceForOwner({
                gatewayId: target.gateway_id, workspaceId: target.workspace_id,
                sessionId: thread.session_id, threadId: thread.thread_id,
              }).toString();
              threadAttention.acceptActivity(route, workspaceKey, key, { ...thread, status: 'running' });
            },
            event(event) {
              if (!event.thread_id || !event.session) return;
              const key = ThreadInput.resourceForOwner({
                gatewayId: target.gateway_id, workspaceId: target.workspace_id,
                sessionId: event.session_id, threadId: event.thread_id,
              }).toString();
              threadAttention.acceptActivity(route, workspaceKey, key, { ...event, thread_id: event.thread_id }, watching(), event.session.title);
            },
          });
        };
        const unsubscribe = subscribeWorkspaceObservation(workspaceKey, observe);
        activityStops.set(route, () => { unsubscribe(); stop(); });
        observe();
      }
      for (const [key, observation] of observations) {
        const editor = open.get(key);
        if (editor && workspaceRequestKey(editor.owner) === observation.route) {
          observation.editor = editor;
          continue;
        }
        observation.stop();
        observations.delete(key);
        if (!tabs.has(key)) threadAttention.acknowledge(observation.editor.owner, key);
      }
      for (const [key, editor] of open) {
        if (observations.has(key) || (!editor.owner.gatewayConnectionId && !ready.has(gatewayWorkspaceKey(editor.owner)))) continue;
        const stop = threadAttention.observe(key, editor.owner,
        message => log.warn('[Thread 执行摘要]', key, message),
        message => log.warn('[Thread 留言摘要]', key, message));
        observations.set(key, { editor, route: workspaceRequestKey(editor.owner), stop });
      }
      threadAttention.setCatalogTargets([...open.values()].filter(editor =>
        editor.owner.gatewayConnectionId || ready.has(gatewayWorkspaceKey(editor.owner))).map(editor => editor.owner),
      (route, error) => log.warn('[Thread 目录状态]', route, error));
    };
    this._register(profiles.onDidChangeCurrentProfile(() => {
      profileGeneration++;
      threadAttention.removeUnread();
      for (const stop of activityStops.values()) stop();
      activityStops.clear();
      subscribeActions();
      sync();
    }));
    this._register(toDisposable(workspaceContext.subscribe(sync)));
    this._register(ThreadInput.onDidChangeRoute(sync));
    this._register(editors.onDidActiveEditorChange(() => {
      sync();
      const owner = watching();
      if (owner) threadAttention.acknowledge(owner);
    }));
    this._register(editors.onDidEditorsChange(({ event }) => {
      if (event.kind === GroupModelChangeKind.EDITOR_OPEN || event.kind === GroupModelChangeKind.EDITOR_CLOSE) sync();
    }));
    this._register(toDisposable(() => {
      for (const stop of activityStops.values()) stop();
      for (const [key, { stop, editor }] of observations) { stop(); threadAttention.acknowledge(editor.owner, key); }
      threadAttention.setCatalogTargets([], () => {});
    }));
    const acknowledgeTab = (event: MouseEvent | KeyboardEvent) => {
      const key = threadAttention.tabKey(event);
      const editor = key && observations.get(key)?.editor;
      if (editor) threadAttention.acknowledge(editor.owner);
    };
    const listen = ({ window, disposables }: IRegisteredCodeWindow) => {
      disposables.add(this._register(addDisposableListener(window.document, 'click', acknowledgeTab, true)));
      disposables.add(this._register(addDisposableListener(window.document, 'keydown', acknowledgeTab, true)));
    };
    for (const window of getWindows()) listen(window);
    this._register(onDidRegisterWindow(listen));
    sync();
  }
}
registerWorkbenchContribution2('backyard.threadAttention', ThreadAttentionContribution, WorkbenchPhase.BlockRestore);

registerAction2(class extends Action2 {
  constructor() {
    super({ id: 'backyard.thread.switch', f1: true,
      title: { value: t('thread.host.selectThread'), original: 'Switch thread in this session' },
      precondition: ContextKeyExpr.equals('activeEditor', ThreadInput.ID),
    });
  }
  run(accessor: ServicesAccessor): void {
    const pane = accessor.get(IEditorService).activeEditorPane;
    if (pane instanceof ThreadPane) pane.openThreadQuickPick();
  }
});

registerAction2(class extends Action2 {
  constructor() {
    super({
      id: 'backyard.thread.find', f1: true,
      title: { value: t('thread.find.title'), original: actionTitles['thread.find.title'] },
      precondition: ContextKeyExpr.equals('activeEditor', ThreadPane.ID),
      keybinding: {
        primary: KeyMod.CtrlCmd | KeyCode.KeyF,
        weight: KeybindingWeight.WorkbenchContrib,
        when: ContextKeyExpr.and(ContextKeyExpr.has('backyardThreadFocus'),
          EditorContextKeys.focus.toNegated(), ContextKeyExpr.not('terminalFocus')),
      },
    });
  }
  run(accessor: ServicesAccessor): void {
    const pane = accessor.get(IEditorService).activeEditorPane;
    if (pane instanceof ThreadPane) pane.openFind();
  }
});
