import { Action2, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { ContextKeyExpr } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { KeyCode, KeyMod } from '../../upstream/src/vs/base/common/keyCodes.js';
import { EditorContextKeys } from '../../upstream/src/vs/editor/common/editorContextKeys.js';
import { KeybindingWeight } from '../../upstream/src/vs/platform/keybinding/common/keybindingsRegistry.js';
import actionTitles from '../../../shared/core/i18n/actionTitles.en.json';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { t } from '../../../shared/core/i18n/index.js';
import { Registry } from '../../upstream/src/vs/platform/registry/common/platform.js';
import { SyncDescriptor } from '../../upstream/src/vs/platform/instantiation/common/descriptors.js';
import { EditorPaneDescriptor, IEditorPaneRegistry } from '../../upstream/src/vs/workbench/browser/editor.js';
import { EditorExtensions, IEditorFactoryRegistry } from '../../upstream/src/vs/workbench/common/editor.js';
import { ThreadInput, ThreadSerializer, UnavailableThreadInput } from './threadInput.js';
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
import { gatewayWorkspaceKey, workspaceRequestKey } from '../../../web/src/api/workspaceIdentity.js';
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

/** 编辑器切走时 Pane 会卸载，打开的 Tab 继续复用原正文观察；分屏不增加观察。 */
class ThreadAttentionContribution extends Disposable {
  constructor(@IEditorService editors: IEditorService, @ILogService log: ILogService,
    @IConfigurationService configuration: IConfigurationService) {
    super();
    const observations = new Map<string, { editor: ThreadInput; route: string; stop: () => void }>();
    this._register(observeReplyNotifications(configuration, log, key => observations.get(key)?.editor.getName()));
    const sync = () => {
      const ready = new Set(workspaceContext.getSnapshot().workspaces
        .filter(workspace => workspace.status === 'ready').map(gatewayWorkspaceKey));
      const open = new Map<string, ThreadInput>();
      for (const { editor } of editors.getEditors(EditorsOrder.SEQUENTIAL)) {
        if (editor instanceof ThreadInput) {
          const key = editor.resource.toString();
          if (!open.has(key) || (editor.owner.gatewayConnectionId && editor === editors.activeEditor)) open.set(key, editor);
        }
      }
      for (const [key, observation] of observations) {
        const editor = open.get(key);
        if (editor && workspaceRequestKey(editor.owner) === observation.route) {
          observation.editor = editor;
          continue;
        }
        observation.stop();
        observations.delete(key);
        if (!editor) threadAttention.acknowledge(key);
      }
      for (const [key, editor] of open) {
        if (observations.has(key) || (!editor.owner.gatewayConnectionId && !ready.has(gatewayWorkspaceKey(editor.owner)))) continue;
        const stop = threadAttention.observe(key, editor.owner, () => {
          const active = editors.activeEditor;
          const document = getActiveDocument();
          return document.visibilityState === 'visible' && document.hasFocus()
            && active instanceof ThreadInput && active.resource.toString() === key;
        }, message => log.warn('[Thread 正文提醒]', key, message),
        message => log.warn('[Thread 留言摘要]', key, message));
        observations.set(key, { editor, route: workspaceRequestKey(editor.owner), stop });
      }
      threadAttention.setCatalogTargets([...open.values()].filter(editor =>
        editor.owner.gatewayConnectionId || ready.has(gatewayWorkspaceKey(editor.owner))).map(editor => editor.owner),
      (route, error) => log.warn('[Thread 目录状态]', route, error));
    };
    this._register(toDisposable(workspaceContext.subscribe(sync)));
    this._register(ThreadInput.onDidChangeRoute(sync));
    this._register(editors.onDidActiveEditorChange(sync));
    this._register(editors.onDidEditorsChange(({ event }) => {
      if (event.kind === GroupModelChangeKind.EDITOR_OPEN || event.kind === GroupModelChangeKind.EDITOR_CLOSE) sync();
    }));
    this._register(toDisposable(() => {
      for (const [key, { stop }] of observations) { stop(); threadAttention.acknowledge(key); }
      threadAttention.setCatalogTargets([], () => {});
    }));
    const listen = ({ window, disposables }: IRegisteredCodeWindow) => {
      disposables.add(this._register(addDisposableListener(window.document, 'click', event => threadAttention.acknowledgeTab(event), true)));
      disposables.add(this._register(addDisposableListener(window.document, 'keydown', event => threadAttention.acknowledgeTab(event), true)));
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
