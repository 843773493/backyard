import ListFeedback from '../../../web/src/components/feedback/ListFeedback.js';
import PanelFeedback from '../../../web/src/components/feedback/PanelFeedback.js';
import { terminalDisplayId } from '../../../web/src/components/panels/bottomPanel/terminalDisplay.js';
import { failureSummary } from "../../../shared/core/failurePresentation";
import { getSession, getThreadSelection } from '../../../web/src/api/session/sessions.js';
import { HttpRequestError } from '../../../web/src/api/http.js';
import { gatewayWorkspaceKey, workspaceRequestKey, type GatewayWorkspaceRequestTarget, type WorkspaceRouteOwner } from "../../../web/src/api/workspaceIdentity.js";
import { t } from '../../../shared/core/i18n/index.js';
import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { flushSync } from 'react-dom';
import type { GatewayWorkspace } from '../../../web/src/types/backend.js';
import { EditorsOrder } from '../../upstream/src/vs/workbench/common/editor.js';
import { TerminalEditorInput, terminalNameError, pickTerminalIcon, terminalConnectionIntent, terminalUri, workspaceTerminalViewId, writeTerminalDrag, type TerminalEditorOptions } from '../resources/terminalEditor.js';
import type { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import type { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import type { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import type { IContextMenuService } from '../../upstream/src/vs/platform/contextview/browser/contextView.js';
import type { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { InlineEditInputBox } from '../../upstream/src/vs/workbench/browser/parts/views/inlineEditInputBox.js';
import Severity from '../../upstream/src/vs/base/common/severity.js';
import type { IHoverService } from '../../upstream/src/vs/platform/hover/browser/hover.js';
import { Separator, toAction } from '../../upstream/src/vs/base/common/actions.js';
import { TerminalContent } from '../../../web/src/components/panels/bottomPanel/TerminalContent.js';
import { TerminalThemeContext } from '../../../web/src/components/panels/bottomPanel/TerminalSnapshotView.js';
import type { IColorTheme } from '../../upstream/src/vs/platform/theme/common/themeService.js';
import { getTerminalTheme } from '../theme/terminalColors.js';
import { BrowserContent } from '../../../web/src/components/panels/bottomPanel/BrowserContent.js';
import { useWorkspaceResources } from '../../../web/src/hooks/workspace/useWorkspaceResources.js';
import type { DispatchWorkspaceResourceAction } from '../../../web/src/hooks/workspace/resourceActions.js';
import type { WorkspaceResourceDTO } from '../../../web/src/api/workspaceResources.js';
import { resourceActionCommand } from '../resources/runtimeActions.js';
import { BROWSE_BROWSER_CAPTURES, CHOOSE_BROWSER_HTML, OPEN_BROWSER_EDITOR } from '../resources/browserEditor.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { managementGateway, managementWorkspace, onDidChangePanelManagementTarget } from '../workspace/managementTarget.js';
import { selectPanelWorkspace } from './workspacePanelState.js';
import { publishPanelToolbar, releasePanelToolbar } from './panelToolbar.js';
import type { PanelToolbarControl } from '../../../web/src/components/panels/bottomPanel/PanelToolbar.js';
import type { IDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { ChatItemMenuContext } from '../../../web/src/components/chat/itemContextMenu.js';
import { ChatItemMenu } from '../sessions/chatItemMenu.js';
import { ThreadInput, threadOpenOptions } from '../sessions/threadInput.js';
import { ReactSurface } from '../react/surface.js';
import { TaskView } from '../sessions/taskView.js';
import { FileTransferViewPanel } from './fileTransferView.js';
import { productStyles } from '../react/productStyles.js';
import style from './workspacePanelView.css?text';
import panelStyle from '../../../web/src/styles/workspace/terminalPanel.css?text';

type PanelKind = 'terminal' | 'browser' | 'persistentTasks' | 'transfers';
const panelKinds: Record<string, PanelKind> = {
  [workspaceTerminalViewId]: 'terminal',
  'backyard.browser.view': 'browser',
  'backyard.persistentTasks.tasks': 'persistentTasks',
  'backyard.transfers.view': 'transfers',
};
const panelViewIds = Object.fromEntries(Object.entries(panelKinds).map(([id, kind]) => [kind, id])) as Record<PanelKind, string>;
const panelLabelKeys: Record<PanelKind, string> = {
  terminal: 'workbench.view.workspaceTerminal', browser: 'workbench.view.browser',
  persistentTasks: 'workbench.view.persistentTasks',
  transfers: 'workbench.view.fileTransfers',
};
const ToolbarView = createContext<string | null>(null);
interface TerminalHostServices {
  menus: IContextMenuService;
  instantiation: IInstantiationService;
}
const TerminalHost = createContext<TerminalHostServices | null>(null);
function TerminalNameInput({ name, finish }: { name: string; finish: (title?: string) => void }) {
  const { instantiation } = useContext(TerminalHost)!;
  const container = useRef<HTMLDivElement>(null);
  const onFinish = useRef(finish);
  onFinish.current = finish;
  useLayoutEffect(() => {
    const node = container.current!;
    const editor = instantiation.createInstance(InlineEditInputBox, node, {
      validationMessage: value => {
        const content = terminalNameError(value);
        return content ? { content, severity: Severity.Error } : null;
      },
      onFinish: async (value, accepted) => {
        // 键盘结束编辑后回焦原行，点击其他控件时保留用户的新焦点。
        if (node.ownerDocument.activeElement === node.ownerDocument.body) {
          node.parentElement?.querySelector<HTMLButtonElement>('.terminal-panel-list-item')?.focus();
        }
        onFinish.current(accepted ? value : undefined);
      },
    }, { value: name, ariaLabel: t('bottom.terminal.rename') });
    return () => editor.dispose();
  }, [instantiation, name]);
  return <div ref={container} className="terminal-panel-name-input" onKeyDown={event => event.stopPropagation()}
    onContextMenu={event => event.stopPropagation()} />;
}
function NativeProductToolbar({ controls }: { controls: readonly PanelToolbarControl[] }) {
  const viewId = useContext(ToolbarView);
  const owner = useRef({});
  useLayoutEffect(() => { if (viewId) publishPanelToolbar(owner.current, viewId, controls); }, [viewId, controls]);
  useLayoutEffect(() => () => releasePanelToolbar(owner.current), [viewId]);
  return null;
}
const toolbar = (controls: readonly PanelToolbarControl[]) => <NativeProductToolbar controls={controls} />;
interface ResourceReveal { owner: WorkspaceRouteOwner; resourceId: string; temporary: boolean }

function WorkspaceConnections({ workspace, route, input, active, kind, editors, commands, notifications, reveal }: {
  editors: IEditorService; workspace: GatewayWorkspace; route: GatewayWorkspaceRequestTarget; input: ThreadInput | null; active: boolean; kind: 'terminal' | 'browser';
  commands: ICommandService; notifications: INotificationService; reveal?: ResourceReveal;
}) {
  const { menus, instantiation } = useContext(TerminalHost)!;
  const dispatch = useCallback<DispatchWorkspaceResourceAction>((action, source) => commands.executeCommand<WorkspaceResourceDTO | undefined>(
    resourceActionCommand(action), { owner: { gatewayId: workspace.gateway_id, workspaceId: workspace.workspace_id }, resource: source.resource, source },
  ).catch((cause: unknown) => { notifications.error(cause instanceof Error ? cause : String(cause)); throw cause; }), [commands, notifications, workspace.gateway_id, workspace.workspace_id]);
  const [previousView, setView] = useState({ reveal, id: reveal?.resourceId ?? null, showAll: reveal?.temporary ?? false });
  // 显式定位立即生效。选择、显示范围和定位共用同一个快照。
  const view = previousView.reveal === reveal ? previousView
    : { reveal, id: reveal?.resourceId ?? previousView.id, showAll: reveal?.temporary ?? false };
  if (view !== previousView) setView(view);
  const { id: selected, showAll } = view;
  const controller = useWorkspaceResources(0, route, kind, active, dispatch,
    kind === 'terminal' && !showAll ? 'workspace' : undefined);
  // 打开的原生编辑器决定显示位置，面板选择与资源归属仍保持原样。
  const subscribeEditors = useCallback((changed: () => void) => {
    if (kind !== 'terminal') return () => {};
    const listener = editors.onDidEditorsChange(changed);
    return () => listener.dispose();
  }, [editors, kind]);
  const terminalPlacement = useSyncExternalStore(subscribeEditors, () => kind === 'terminal'
    ? JSON.stringify(editors.getEditors(EditorsOrder.SEQUENTIAL).flatMap(({ editor }) =>
      editor instanceof TerminalEditorInput && editor.route.gateway_id === route.gateway_id
        && editor.route.workspace_id === route.workspace_id ? [editor.terminalId] : [],
    ).sort()) : '[]');
  const editorTerminalIds = useMemo(() => new Set<string>(JSON.parse(terminalPlacement)), [terminalPlacement]);
  const panelTerminals = kind === 'terminal' ? controller.items.filter(item => !editorTerminalIds.has(item.resource_id)) : [];
  const panelSelection = selected && editorTerminalIds.has(selected) ? null : selected;
  const connectionIntent = useMemo(() => terminalConnectionIntent(route), [route]);
  const setSelected = (id: string | null) => setView(current => current.id === id ? current : { ...current, id });
  const selectOpenedResource = (resource: WorkspaceResourceDTO) => {
    setView(current => current === view ? {
      ...current, id: resource.resource_id,
      showAll: current.showAll || kind === 'terminal' && resource.retention_scope === 'thread',
    } : current);
  };
  const replaceSelection = (expectedId: string, replacementId: string | null) => {
    // 删除回执和编辑器打开结果只替换原选择，保留期间切换或重新定位的资源。
    setView(current => current.id === expectedId ? { ...current, id: replacementId } : current);
  };
  const container = useRef<HTMLDivElement>(null);
  const found = (kind === 'terminal' ? panelTerminals : controller.items).some(item => item.resource_id === selected);
  useEffect(() => {
    if (active && reveal?.resourceId === selected && found) {
      container.current?.querySelector<HTMLElement>('.terminal-panel-list button.active, .resource-tree-item.is-selected .resource-tree-main')?.focus();
    }
  }, [active, reveal, selected, found]);
  const menu = useMemo(() => kind === 'browser' ? instantiation.createInstance(ChatItemMenu) : undefined, [kind, instantiation]);
  useEffect(() => () => menu?.dispose(), [menu]);
  const openSource = async (source: { session_id: string; thread_id: string }) => {
    // 来源是创建时的事实。用户请求跳转时才读取当前目录，主 Thread 直接复用 Session 回执。
    const key = workspaceRequestKey(route);
    try {
      const session = await getSession(0, source.session_id, key);
      if (session.session_id !== source.session_id || session.workspace_id !== route.workspace_id) {
        throw new Error(t('thread.host.initializeOwnerMismatch'));
      }
      const child = session.thread_id === source.thread_id ? undefined
        : await getThreadSelection(0, key, source.session_id, source.thread_id);
      if (child?.thread_delete_operation) return notifications.warn(t('bottom.sourceUnavailable'));
      await editors.openEditor(new ThreadInput({ gatewayId: route.gateway_id, workspaceId: route.workspace_id,
        gatewayConnectionId: route.gateway_connection_id, workspaceKey: gatewayWorkspaceKey(route),
        sessionId: source.session_id, threadId: source.thread_id, title: child?.display_title || session.title }),
        threadOpenOptions(route.gateway_connection_id, { pinned: true, backyardSession: session }));
    } catch (error) {
      if (error instanceof HttpRequestError && (error.status === 404 || error.status === 410)) {
        notifications.warn(t('bottom.sourceUnavailable'));
      } else notifications.error(error instanceof Error ? error : String(error));
    }
  };
  const currentThread = input ? { session_id: input.owner.sessionId, thread_id: input.owner.threadId } : null;
  return <div ref={container} className="native-workspace-panel-product panel-feedback-host">
    {kind === 'browser' ? <ChatItemMenuContext.Provider value={menu!.show}><BrowserContent onSource={openSource} controller={controller} workspaceId={route}
      currentThread={currentThread} active={active} selectedId={selected} onSelect={setSelected}
      onReplaceSelection={replaceSelection} onResourceOpened={selectOpenedResource} renderToolbar={toolbar}
      onOpenEditor={id => void commands.executeCommand(OPEN_BROWSER_EDITOR,
        { gatewayId: workspace.gateway_id, workspaceId: workspace.workspace_id }, id, undefined, route)
        .then(opened => {
          if (opened) replaceSelection(id, null);
        })
        .catch((error: unknown) => notifications.error(String(error)))}
      onChooseHtml={() => commands.executeCommand<string | undefined>(CHOOSE_BROWSER_HTML, { gatewayId: workspace.gateway_id, workspaceId: workspace.workspace_id }, route)}
      onBrowseCaptures={() => void commands.executeCommand(BROWSE_BROWSER_CAPTURES, { gatewayId: workspace.gateway_id, workspaceId: workspace.workspace_id }, route)}
    /></ChatItemMenuContext.Provider>
    : <section className="terminal-panel native-workspace-panel-product" data-testid="terminal-panel">
    <TerminalContent onSource={openSource} apiPort={0} selectorItems={controller.items} controller={{ ...controller, items: panelTerminals }} currentThread={currentThread} active={active}
      onDragTerminal={(entry, transfer) => writeTerminalDrag(transfer, route, entry.resource_id, container.current?.ownerDocument)}
      onMoveToEditor={async entry => {
        const document = container.current?.ownerDocument;
        const options: TerminalEditorOptions = { pinned: true, terminalPlacement: {
          gatewayConnectionId: route.gateway_connection_id,
          disconnected: connectionIntent.isDisconnected(entry.resource_id),
          displayId: document && terminalDisplayId(document, route, entry.resource_id, 'panel'),
        } };
        await editors.openEditor({ resource: terminalUri(route, entry.resource_id), options });
      }}
      threadTargetUnavailable={false} workspaceId={route} workspaceName={workspace.name}
      selectedId={panelSelection} onSelect={id => {
        if (!id || !editorTerminalIds.has(id)) return setSelected(id);
        const target = editors.getEditors(EditorsOrder.SEQUENTIAL).find(({ editor }) => editor instanceof TerminalEditorInput
          && editor.route.gateway_id === route.gateway_id && editor.route.workspace_id === route.workspace_id && editor.terminalId === id);
        if (target) void editors.openEditor(target.editor, {}, target.groupId).catch(cause => notifications.error(String(cause)));
      }} onReplaceSelection={replaceSelection}
      connectionIntent={connectionIntent}
      onResourceOpened={selectOpenedResource} renderToolbar={toolbar}
      showAll={showAll} onShowAll={all => setView(current => ({
        ...current, showAll: all,
        id: all || controller.items.some(item => item.resource_id === current.id && item.retention_scope === 'workspace') ? current.id : null,
      }))}
      renderNameInput={(name, finish) => <TerminalNameInput name={name} finish={finish} />}
      pickTerminalIcon={() => pickTerminalIcon(instantiation)}
      showTerminalMenu={(anchor, controls) => {
        const actions = controls.flatMap((control, index) => [
          ...(index && controls[index - 1].group !== control.group ? [new Separator()] : []),
          toAction({ id: `backyard.terminal.${control.id}`, label: control.label, tooltip: control.tooltip,
          enabled: !control.disabled, run: async () => { await control.run(); } })]);
        menus.showContextMenu({ getAnchor: () => anchor, getActions: () => actions });
      }} />
    </section>}
  </div>;
}

function WorkspaceProduct({ kind, workspace, route, editors, active, input, commands, notifications, reveal }: {
  kind: Exclude<PanelKind, 'transfers'>; workspace: GatewayWorkspace; route: GatewayWorkspaceRequestTarget; editors: IEditorService; active: boolean; input: ThreadInput | null;
  commands: ICommandService; notifications: INotificationService; reveal?: ResourceReveal;
}) {
  const owner = { workspaceKey: gatewayWorkspaceKey(workspace), workspaceId: workspace.workspace_id };
  switch (kind) {
    case 'persistentTasks': return <TaskView owner={owner} route={route} editors={editors} active={active} goalSessionId={input?.owner.sessionId ?? null} />;
    case 'terminal': case 'browser': return <WorkspaceConnections editors={editors} workspace={workspace} route={route} input={input} active={active} kind={kind} commands={commands} notifications={notifications} reveal={reveal} />;
  }
}

function WorkspacePanelView({ editors, kind, visible, commands, notifications, reveal }: {
  editors: IEditorService; kind: Exclude<PanelKind, 'transfers'>; visible: boolean;
  commands: ICommandService; notifications: INotificationService; reveal?: ResourceReveal;
}) {
  const snapshot = useSyncExternalStore(workspaceContext.subscribe, workspaceContext.getSnapshot);
  const [visited, setVisited] = useState(new Map<string, { workspace: GatewayWorkspace; route: GatewayWorkspaceRequestTarget }>());
  const [activeEditor, setActiveEditor] = useState(editors.activeEditor);
  useEffect(() => {
    const listener = editors.onDidActiveEditorChange(() => setActiveEditor(editors.activeEditor));
    return () => listener.dispose();
  }, [editors]);
  useEffect(() => { if (visible) void workspaceContext.refresh().catch(cause => notifications.error(cause)); }, [visible, notifications]);
  let current: GatewayWorkspace | undefined, scopeError: string | undefined;
  let connectionId: string | undefined;
  if (snapshot.gatewayId) {
    try {
      const target = managementGateway('panel');
      current = managementWorkspace('panel', target);
      connectionId = target.gateway_connection_id ?? undefined;
    } catch (cause) { scopeError = cause instanceof Error ? cause.message : String(cause); }
  }
  const gatewayId = current?.gateway_id, workspaceId = current?.workspace_id;
  const route = useMemo(() => gatewayId && workspaceId
    ? { gateway_id: gatewayId, workspace_id: workspaceId, gateway_connection_id: connectionId } : undefined,
  [gatewayId, workspaceId, connectionId]);
  const currentKey = route ? gatewayWorkspaceKey(route) : undefined;
  const products = new Map(visited);
  if (currentKey && current && route) products.set(currentKey, { workspace: current, route });
  useEffect(() => {
    if (currentKey && current && route) setVisited(previous => new Map(previous).set(currentKey, { workspace: current, route }));
    // 已移除的工作区不再保留观察者或未保存表单。
    if (!snapshot.loading && !snapshot.error) setVisited(previous => new Map([...previous].filter(([id]) => snapshot.workspaces.some(item => gatewayWorkspaceKey(item) === id))));
  }, [currentKey, current, route, snapshot.workspaces, snapshot.loading, snapshot.error]);
  const problem = snapshot.error ? t('workbench.panel.readFailed', snapshot.error) : scopeError ? failureSummary(scopeError) : undefined;
  const retry = () => void workspaceContext.refresh().catch(cause => notifications.error(cause));
  return <div className={`native-workspace-panel panel-feedback-host${kind === 'persistentTasks' ? ' native-workspace-persistent-tasks' : ''}`} data-workspace-id={current?.workspace_id ?? ''} data-panel-kind={kind}>
    {problem ? current && !scopeError
      ? <div className="workspace-panel-problem"><PanelFeedback message={problem} retry={retry} retrying={snapshot.loading} /></div>
      : <ListFeedback kind="error" message={problem} retry={retry} retrying={snapshot.loading} />
      : !snapshot.loading && !current ? <p>{t('workbench.panel.chooseWorkspace')}</p> : null}
    {[...products].map(([key, { workspace, route }]) => {
      const selected = !scopeError && key === currentKey;
      const input = activeEditor instanceof ThreadInput && activeEditor.owner.workspaceKey === key ? activeEditor : null;
      return <section key={key} className="native-workspace-panel-content" hidden={!selected} aria-label={t('workbench.panel.label', t(panelLabelKeys[kind]), workspace.name)}>
        <ToolbarView.Provider value={visible && selected ? panelViewIds[kind] : null}><WorkspaceProduct kind={kind} workspace={workspace} route={route} editors={editors} active={visible && selected} input={input} commands={commands} notifications={notifications}
          reveal={reveal?.owner.gatewayId === workspace.gateway_id && reveal.owner.workspaceId === workspace.workspace_id
            && reveal.owner.gatewayConnectionId === route.gateway_connection_id ? reveal : undefined} /></ToolbarView.Provider>
      </section>;
    })}
  </div>;
}

/** 只装配原产品与原生视图生命周期，不维护第二套业务状态。 */
export class WorkspacePanelSurface {
  private readonly surface: ReactSurface;
  private readonly kind: PanelKind;
  private visible: boolean;
  private reveal?: ResourceReveal;
  private readonly selectionListener: IDisposable;
  constructor(container: HTMLElement, private readonly editors: IEditorService, id: string, visible: boolean,
    private readonly notifications: INotificationService, private readonly commands: ICommandService,
    private readonly terminalHost: TerminalHostServices, private readonly hover: IHoverService, private theme: IColorTheme, onDiagnostic?: (message: string) => void) {
    const kind = panelKinds[id];
    if (!kind) throw new Error(t('workbench.panel.unregistered', id));
    this.kind = kind;
    this.surface = terminalHost.instantiation.createInstance(ReactSurface, container, [...productStyles, panelStyle, style], onDiagnostic);
    this.selectionListener = onDidChangePanelManagementTarget(() => {
        this.reveal = undefined;
        this.render();
    });
    this.visible = visible; this.render();
  }
  setVisible(visible: boolean): void { this.visible = visible; this.render(); }
  setTheme(theme: IColorTheme): void { this.theme = theme; this.render(); }
  revealResource(owner: WorkspaceRouteOwner, resourceId: string, temporary: boolean): void {
    // 编辑器关闭会同步更新资源列表，先提交定位及范围，避免用旧选择挂载终端。
    flushSync(() => {
      selectPanelWorkspace(owner);
      this.reveal = { owner: { ...owner }, resourceId, temporary };
      this.render();
    });
  }
  focus(): void {
    this.surface.focus(this.kind === 'transfers'
      ? '.transfer-filters button[aria-pressed="true"]' : '.native-workspace-panel-content:not([hidden]) :is(button,input,select)');
  }
  dispose(): void { this.selectionListener.dispose(); this.surface.dispose(); }
  private render(): void {
    if (this.kind === 'transfers') {
      this.surface.render(<ToolbarView.Provider value={panelViewIds.transfers}><FileTransferViewPanel visible={this.visible} renderToolbar={toolbar} hover={this.hover} /></ToolbarView.Provider>);
      return;
    }
    this.surface.render(<TerminalThemeContext.Provider value={getTerminalTheme(this.theme)}><TerminalHost.Provider value={this.terminalHost}><WorkspacePanelView editors={this.editors} kind={this.kind} visible={this.visible} commands={this.commands} notifications={this.notifications} reveal={this.reveal} /></TerminalHost.Provider></TerminalThemeContext.Provider>);
  }
}
