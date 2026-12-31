import { createRef, useCallback, useEffect, useMemo, useState, useSyncExternalStore, type RefObject } from 'react';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { ThemeIcon } from '../../upstream/src/vs/base/common/themables.js';
import { Disposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import type { CancellationToken } from '../../upstream/src/vs/base/common/cancellation.js';
import { getWindowById, type Dimension } from '../../upstream/src/vs/base/browser/dom.js';
import { Extensions as DragAndDropExtensions, LocalSelectionTransfer, type IDragAndDropContributionRegistry } from '../../upstream/src/vs/platform/dnd/browser/dnd.js';
import { Registry } from '../../upstream/src/vs/platform/registry/common/platform.js';
import { SyncDescriptor } from '../../upstream/src/vs/platform/instantiation/common/descriptors.js';
import { IStorageService } from '../../upstream/src/vs/platform/storage/common/storage.js';
import { ITelemetryService } from '../../upstream/src/vs/platform/telemetry/common/telemetry.js';
import { IThemeService } from '../../upstream/src/vs/platform/theme/common/themeService.js';
import { ILogService } from '../../upstream/src/vs/platform/log/common/log.js';
import { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { TerminalIconPicker } from '../../upstream/src/vs/workbench/contrib/terminal/browser/terminalIconPicker.js';
import type { IEditorOptions } from '../../upstream/src/vs/platform/editor/common/editor.js';
import { registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import { EditorExtensions, EditorInputCapabilities, type IEditorFactoryRegistry, type IEditorOpenContext, type IEditorSerializer, type IUntypedEditorInput } from '../../upstream/src/vs/workbench/common/editor.js';
import { EditorInput } from '../../upstream/src/vs/workbench/common/editor/editorInput.js';
import { DraggedEditorIdentifier } from '../../upstream/src/vs/workbench/browser/dnd.js';
import { EditorPaneDescriptor, type IEditorPaneRegistry } from '../../upstream/src/vs/workbench/browser/editor.js';
import { EditorPane } from '../../upstream/src/vs/workbench/browser/parts/editor/editorPane.js';
import type { IEditorGroup } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { IEditorResolverService, RegisteredEditorPriority } from '../../upstream/src/vs/workbench/services/editor/common/editorResolverService.js';
import { t } from '../../../shared/core/i18n/index.js';
import type { GatewayWorkspaceRequestTarget } from '../../../web/src/api/workspaceIdentity.js';
import { getWorkspaceResource, observeWorkspaceResources, type WorkspaceResourceDTO } from '../../../web/src/api/workspaceResources.js';
import { TerminalViewer, terminalIcon, terminalName, type TerminalConnectionIntent, type TerminalViewerHandle } from '../../../web/src/components/panels/bottomPanel/TerminalViewer.js';
import { beginTerminalDisplayMove, terminalDisplayId } from '../../../web/src/components/panels/bottomPanel/terminalDisplay.js';
import { TerminalThemeContext } from '../../../web/src/components/panels/bottomPanel/TerminalSnapshotView.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { ReactSurface } from '../react/surface.js';
import { productStyles } from '../react/productStyles.js';
import { getTerminalTheme } from '../theme/terminalColors.js';
import panelStyle from '../../../web/src/styles/workspace/terminalPanel.css?text';

export const terminalScheme = 'backyard-terminal';
export const workspaceTerminalViewId = 'backyard.workspace.terminal';
export const terminalDragType = 'application/vnd.backyard.terminal';

export function terminalUri(route: GatewayWorkspaceRequestTarget, id: string): URI {
  return URI.from({ scheme: terminalScheme, authority: route.gateway_id, path: `/${route.workspace_id}/${id}` });
}

// 工作台本地的连接意图随资源移动，终端进程和传输授权仍由 Workspace 管理。
const disconnectedTerminals = new Set<string>();

export function terminalConnectionIntent(route: GatewayWorkspaceRequestTarget): TerminalConnectionIntent {
  return {
    isDisconnected: id => disconnectedTerminals.has(terminalUri(route, id).toString()),
    setDisconnected: (id, disconnected) => {
      const key = terminalUri(route, id).toString();
      if (disconnected) disconnectedTerminals.add(key);
      else disconnectedTerminals.delete(key);
    },
  };
}

function parseTerminalUri(resource: URI): { gateway_id: string; workspace_id: string; terminalId: string } | undefined {
  const match = /^\/([^/]+)\/(term_[a-z0-9]+)$/.exec(resource.path);
  if (resource.scheme !== terminalScheme || !resource.authority || !match || resource.query || resource.fragment) return;
  return { gateway_id: resource.authority, workspace_id: match[1], terminalId: match[2] };
}

export interface TerminalEditorOptions extends IEditorOptions {
  terminalPlacement?: { gatewayConnectionId?: string; disconnected: boolean; displayId?: string };
}

export class TerminalEditorInput extends EditorInput {
  static readonly ID = 'backyard.editor.terminal';
  readonly resource: URI;
  private name = t('workbench.view.workspaceTerminal');
  private icon = 'terminal';
  private readonly routeChange = this._register(new Emitter<void>());
  readonly onDidChangeRoute = this.routeChange.event;
  actionPending = false;

  constructor(private requestTarget: GatewayWorkspaceRequestTarget, readonly terminalId: string) {
    super();
    this.resource = terminalUri(requestTarget, terminalId);
  }

  setDisconnected(disconnected: boolean): void {
    terminalConnectionIntent(this.route).setDisconnected(this.terminalId, disconnected);
  }

  get route(): GatewayWorkspaceRequestTarget { return this.requestTarget; }
  setConnection(gatewayConnectionId: string | undefined): void {
    if (this.route.gateway_connection_id === gatewayConnectionId) return;
    this.requestTarget = { ...this.route, gateway_connection_id: gatewayConnectionId };
    this.routeChange.fire();
  }

  get typeId(): string { return TerminalEditorInput.ID; }
  override get editorId(): string { return TerminalEditorInput.ID; }
  override get capabilities(): EditorInputCapabilities { return EditorInputCapabilities.Readonly | EditorInputCapabilities.Singleton; }
  override getName(): string { return this.name; }
  override getIcon(): ThemeIcon { return ThemeIcon.fromId(this.icon); }
  override matches(other: EditorInput | IUntypedEditorInput): boolean {
    return other instanceof TerminalEditorInput && other.resource.toString() === this.resource.toString();
  }

  updateLabel(entry: WorkspaceResourceDTO): void {
    const name = terminalName(entry), icon = terminalIcon(entry);
    if (name === this.name && icon === this.icon) return;
    this.name = name;
    this.icon = icon;
    this._onDidChangeLabel.fire();
  }

  async read(signal?: AbortSignal): Promise<WorkspaceResourceDTO> {
    const entry = await getWorkspaceResource(0, this.route, this.terminalId, signal, false);
    if (entry.kind !== 'terminal' || entry.resource_id !== this.terminalId || entry.workspace_id !== this.route.workspace_id) {
      throw new Error(t('workbench.resource.sourceMismatch'));
    }
    if (entry.status === 'deleted') {
      this.setDisconnected(false);
      throw new Error(t('workbench.resource.deleted'));
    }
    return entry;
  }
}

function readTerminalTransfer(data: string): ({ resource: URI } & NonNullable<TerminalEditorOptions["terminalPlacement"]>) | undefined {
  try {
    const value: unknown = JSON.parse(data);
    if (!Array.isArray(value) || (value.length < 2 || value.length > 4) || typeof value[0] !== 'string'
      || (value[1] !== null && (typeof value[1] !== 'string' || !value[1].trim()))
      || (value.length >= 3 && typeof value[2] !== 'boolean')
      || (value.length === 4 && typeof value[3] !== 'string')) return;
    const resource = URI.parse(value[0], true);
    if (parseTerminalUri(resource)) return { resource, gatewayConnectionId: value[1] ?? undefined, disconnected: value[2] === true, displayId: value[3] };
  } catch { /* 忽略不符合 Workbench 终端格式的传输数据。 */ }
}

function serializeTerminal(route: GatewayWorkspaceRequestTarget, terminalId: string): string {
  return JSON.stringify([terminalUri(route, terminalId).toString(), route.gateway_connection_id ?? null]);
}

export function writeTerminalDrag(transfer: DataTransfer, route: GatewayWorkspaceRequestTarget, terminalId: string, panelDocument?: Document): void {
  // 原生编辑器组以 copy 接收资源 MIME。提交位置变化仍由编辑器开关决定。
  transfer.effectAllowed = 'copyMove';
  const disconnected = terminalConnectionIntent(route).isDisconnected(terminalId);
  const data = [terminalUri(route, terminalId).toString(), route.gateway_connection_id ?? null, disconnected];
  const displayId = panelDocument && terminalDisplayId(panelDocument, route, terminalId, 'panel');
  if (displayId) data.push(displayId);
  transfer.setData(terminalDragType, JSON.stringify(data));
}

export function draggedTerminalEditor(): { editor: TerminalEditorInput; groupId: number } | undefined {
  const transfer = LocalSelectionTransfer.getInstance<DraggedEditorIdentifier>().getData(DraggedEditorIdentifier.prototype);
  if (transfer?.length !== 1) return;
  const { editor, groupId } = transfer[0].identifier;
  if (editor instanceof TerminalEditorInput) return { editor, groupId };
}

export function terminalNameError(value: string): string | undefined {
  const title = value.trim();
  return !title || [...title].length > 120 ? t('bottom.terminal.invalidName') : undefined;
}

export function inputTerminalName(quick: IQuickInputService, name: string): Promise<string | undefined> {
  return quick.input({ title: t('bottom.terminal.rename'), value: name,
    validateInput: async value => terminalNameError(value),
  });
}

export async function pickTerminalIcon(instantiation: IInstantiationService): Promise<string | undefined> {
  const picker = instantiation.createInstance(TerminalIconPicker);
  try {
    const icon = await picker.pickIcons(t('bottom.terminal.changeIcon'));
    return icon === undefined ? undefined : icon?.id ?? '';
  } finally { picker.dispose(); }
}

Registry.as<IDragAndDropContributionRegistry>(DragAndDropExtensions.DragAndDropContribution).register({
  dataFormatKey: terminalDragType,
  getEditorInputs(data) {
    const transfer = readTerminalTransfer(data);
    if (!transfer) return [];
    const { resource, ...terminalPlacement } = transfer;
    const options: TerminalEditorOptions = { terminalPlacement };
    return [{ resource, options }];
  },
  setData(resources, event) {
    const source = draggedTerminalEditor();
    if (source && resources.some(({ resource }) => resource.toString() === source.editor.resource.toString())) {
      const transfer = event.dataTransfer;
      if (transfer) writeTerminalDrag(transfer, source.editor.route, source.editor.terminalId);
    }
  },
});

class TerminalEditorResolver extends Disposable {
  constructor(@IEditorResolverService resolver: IEditorResolverService) {
    super();
    this._register(resolver.registerEditor(`${terminalScheme}:/**`, {
      id: TerminalEditorInput.ID, label: t('workbench.view.workspaceTerminal'), priority: RegisteredEditorPriority.exclusive,
    }, { canSupportResource: resource => resource.scheme === terminalScheme, singlePerResource: true }, {
      createEditorInput: ({ resource, options }, group) => {
        const identity = parseTerminalUri(resource);
        if (!identity) throw new Error(t('workbench.resource.sourceMismatch'));
        const { terminalId, ...owner } = identity;
        const placement = (options as TerminalEditorOptions | undefined)?.terminalPlacement;
        const route = { ...owner, gateway_connection_id: placement?.gatewayConnectionId };
        // 原生 resolver 已确定目标分组，此时标签仍未加入集合，面板还没有释放显示。
        const document = getWindowById(group.windowId)?.window.document;
        if (document && placement?.displayId) beginTerminalDisplayMove(document, placement.displayId, route, terminalId, 'panel');
        return { editor: new TerminalEditorInput(route, terminalId), options };
      },
    }));
  }
}

class TerminalEditorSerializer implements IEditorSerializer {
  canSerialize(editor: EditorInput): boolean { return editor instanceof TerminalEditorInput; }
  serialize(editor: EditorInput): string | undefined {
    if (editor instanceof TerminalEditorInput) return serializeTerminal(editor.route, editor.terminalId);
  }
  deserialize(_instantiation: unknown, serialized: string): TerminalEditorInput | undefined {
    const transfer = readTerminalTransfer(serialized);
    if (!transfer) return;
    const identity = parseTerminalUri(transfer.resource);
    if (!identity) return;
    const { terminalId, ...owner } = identity;
    return new TerminalEditorInput({ ...owner, gateway_connection_id: transfer.gatewayConnectionId }, terminalId);
  }
}

/** 观察与补读仍走原工作区资源入口。该编辑器只呈现同一个终端。 */
function TerminalEditorView({ input, viewer, refresh, onFrameReady }: {
  input: TerminalEditorInput; viewer: RefObject<TerminalViewerHandle>; refresh: number;
  onFrameReady: (frame: HTMLIFrameElement) => void;
}) {
  const subscribe = useCallback((changed: () => void) => {
    const listener = input.onDidChangeRoute(changed);
    return () => listener.dispose();
  }, [input]);
  const route = useSyncExternalStore(subscribe, () => input.route);
  const connectionIntent = useMemo(() => terminalConnectionIntent(route), [route]);
  const [snapshot, setSnapshot] = useState<{ route: GatewayWorkspaceRequestTarget; entry?: WorkspaceResourceDTO; error?: string }>();
  const entry = snapshot?.route === route ? snapshot.entry ?? null : null;
  const error = snapshot?.route === route ? snapshot.error : undefined;
  useEffect(() => {
    const lifetime = new AbortController();
    let read: AbortController | undefined;
    const failed = (cause: unknown) => {
      if (!lifetime.signal.aborted && input.route === route) setSnapshot({ route, error: errorMessage(cause) });
    };
    void observeWorkspaceResources(0, route, ids => {
      if (ids && !ids.includes(input.terminalId)) return;
      read?.abort();
      const request = read = new AbortController();
      void input.read(request.signal).then(resource => {
        if (request.signal.aborted || input.route !== route) return;
        input.updateLabel(resource);
        setSnapshot({ route, entry: resource });
      }, cause => { if (!request.signal.aborted) failed(cause); });
    }, lifetime.signal).then(() => {
      read?.abort();
      failed(new Error(t('bottom.terminal.editorObservationEnded')));
    }, cause => { read?.abort(); failed(cause); });
    return () => { lifetime.abort(); read?.abort(); };
  }, [input, route, refresh]);
  return <TerminalViewer ref={viewer} entry={entry} error={error} apiPort={0} workspaceId={route} outputReloadToken={refresh}
    connectionIntent={connectionIntent} placement="editor" onFrameReady={onFrameReady}>
    {error ? null : <div className="terminal-panel-viewer-empty" role="status">{t('bottom.terminal.loading')}</div>}
  </TerminalViewer>;
}

export class TerminalEditorPane extends EditorPane {
  static readonly ID = 'backyard.editor.terminalPane';
  private container!: HTMLElement;
  private surface?: ReactSurface;
  readonly viewer = createRef<TerminalViewerHandle>();
  private refreshVersion = 0;

  constructor(group: IEditorGroup,
    @IInstantiationService private readonly instantiation: IInstantiationService, @ITelemetryService telemetry: ITelemetryService,
    @IThemeService private readonly terminalThemes: IThemeService, @IStorageService storage: IStorageService,
    @ILogService private readonly log: ILogService) {
    super(TerminalEditorPane.ID, group, telemetry, terminalThemes, storage);
    this._register(terminalThemes.onDidColorThemeChange(() => { if (this.surface) this.renderTerminal(); }));
  }

  protected override createEditor(parent: HTMLElement): void {
    this.container = parent.ownerDocument.createElement('div');
    this.container.className = 'backyard-terminal-editor';
    this.container.tabIndex = -1;
    this.container.style.cssText = 'height:100%;min-height:0;overflow:hidden';
    parent.append(this.container);
  }

  override async setInput(input: EditorInput, options: IEditorOptions | undefined, context: IEditorOpenContext, token: CancellationToken): Promise<void> {
    this.release();
    await super.setInput(input, options, context, token);
    if (!token.isCancellationRequested && this.input === input) {
      this.setOptions(options);
      this.mount();
    }
  }

  override setOptions(options: TerminalEditorOptions | undefined): void {
    super.setOptions(options);
    const placement = options?.terminalPlacement;
    if (placement && this.input instanceof TerminalEditorInput) {
      this.input.setDisconnected(placement.disconnected);
      this.input.setConnection(placement.gatewayConnectionId);
    }
  }

  refresh(): void { this.refreshVersion++; this.renderTerminal(); }
  protected override setEditorVisible(visible: boolean): void {
    super.setEditorVisible(visible);
    if (visible) this.mount();
    else this.release();
  }

  private mount(): void {
    if (!this.isVisible() || this.surface || !(this.input instanceof TerminalEditorInput)) return;
    this.surface = this.instantiation.createInstance(ReactSurface, this.container, [...productStyles, panelStyle], message => this.log.error(message));
    this.renderTerminal();
  }

  private renderTerminal(): void {
    const input = this.input;
    if (!(input instanceof TerminalEditorInput)) return;
    this.surface?.render(<TerminalThemeContext.Provider value={getTerminalTheme(this.terminalThemes.getColorTheme())}>
      <div className="terminal-panel-content" style={{ height: '100%' }}>
        <TerminalEditorView input={input} viewer={this.viewer} refresh={this.refreshVersion} onFrameReady={frame => {
          if (this.container.ownerDocument.activeElement === this.container) frame.focus();
        }} />
      </div>
    </TerminalThemeContext.Provider>);
  }

  private release(): void { this.surface?.dispose(); this.surface = undefined; }
  override clearInput(): void { this.release(); super.clearInput(); }
  override layout(dimension: Dimension): void { this.container.style.height = `${dimension.height}px`; }
  override focus(): void { if (!this.surface?.focus('iframe')) this.container.focus(); }
  override dispose(): void { this.release(); super.dispose(); }
}

Registry.as<IEditorPaneRegistry>(EditorExtensions.EditorPane).registerEditorPane(
  EditorPaneDescriptor.create(TerminalEditorPane, TerminalEditorPane.ID, t('workbench.view.workspaceTerminal')), [new SyncDescriptor(TerminalEditorInput)],
);
Registry.as<IEditorFactoryRegistry>(EditorExtensions.EditorFactory).registerEditorSerializer(TerminalEditorInput.ID, TerminalEditorSerializer);
registerWorkbenchContribution2('backyard.terminalEditor', TerminalEditorResolver, WorkbenchPhase.BlockRestore);
