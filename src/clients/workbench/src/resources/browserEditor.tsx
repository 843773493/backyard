import { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { HtmlPreview, HtmlPreviewInput } from './htmlPreview.js';
import { ITextFileService } from '../../upstream/src/vs/workbench/services/textfile/common/textfiles.js';
import { browserCaptureDownload } from '../../../web/src/api/workspaceResources.js';
import ListFeedback from '../../../web/src/components/feedback/ListFeedback.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import type { Dimension } from '../../upstream/src/vs/base/browser/dom.js';
import { CommandsRegistry, ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { IDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import { ThemeIcon } from '../../upstream/src/vs/base/common/themables.js';
import { IQuickInputService, type IQuickPickItem } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import type { IAnythingQuickAccessProviderRunOptions } from '../../upstream/src/vs/workbench/contrib/search/common/search.js';
import type { SearchInvocationOptions } from '../search/target.js';
import type { ResourcePick } from '../search/quickAccess/quickAccessPicks.js';
import type { CancellationToken } from '../../upstream/src/vs/base/common/cancellation.js';
import { SyncDescriptor } from '../../upstream/src/vs/platform/instantiation/common/descriptors.js';
import type { IEditorOptions } from '../../upstream/src/vs/platform/editor/common/editor.js';
import { ILogService } from '../../upstream/src/vs/platform/log/common/log.js';
import { Registry } from '../../upstream/src/vs/platform/registry/common/platform.js';
import { IStorageService } from '../../upstream/src/vs/platform/storage/common/storage.js';
import { ITelemetryService } from '../../upstream/src/vs/platform/telemetry/common/telemetry.js';
import { IThemeService } from '../../upstream/src/vs/platform/theme/common/themeService.js';
import { EditorPaneDescriptor, IEditorPaneRegistry } from '../../upstream/src/vs/workbench/browser/editor.js';
import { EditorPane } from '../../upstream/src/vs/workbench/browser/parts/editor/editorPane.js';
import { EditorExtensions, IEditorFactoryRegistry, type IEditorOpenContext, type IEditorSerializer, type IUntypedEditorInput } from '../../upstream/src/vs/workbench/common/editor.js';
import { EditorInput } from '../../upstream/src/vs/workbench/common/editor/editorInput.js';
import { IEditorGroup } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { t } from '../../../shared/core/i18n/index.js';
import { workspaceRequestKey, type GatewayWorkspaceRequestTarget, type WorkspaceOwner, type WorkspaceRequestSelection } from '../../../web/src/api/workspaceIdentity.js';
import { getWorkspaceResource } from '../../../web/src/api/workspaceResources.js';
import type { APIResponse } from '../../../web/src/types/backend.js';
import { requestJson, unwrapApiData, workspaceHeader } from '../../../web/src/api/http.js';
import WorkspaceRuntimePreviewArea, { type WorkspaceRuntimePreviewTab } from '../../../web/src/components/workspace/WorkspaceRuntimePreviewArea.js';
import { buildGatewayAttachUrl } from '../../../web/src/utils/attachUrls.js';
import { getFileTransferHost } from '../../../web/src/utils/fileTransferHost.js';
import { productStyles } from '../react/productStyles.js';
import { ReactSurface } from '../react/surface.js';
import { gateway } from '../workspace/agentApi.js';
import { workspaceFileSource } from '../workspace/workspaceFiles.js';

export const CHOOSE_BROWSER_HTML = 'backyard.browser.chooseHtml';
export const OPEN_BROWSER_EDITOR = 'backyard.browser.openEditor';
export const BROWSE_BROWSER_CAPTURES = 'backyard.browser.captures';

async function chooseBrowserHtml(quick: IQuickInputService, owner: WorkspaceOwner, route?: GatewayWorkspaceRequestTarget): Promise<string | undefined> {
  const providerOptions: SearchInvocationOptions & IAnythingQuickAccessProviderRunOptions = {
    searchOwner: owner, searchRoute: route, filesOnly: true, placeholder: '搜索当前工作区的 HTML 文件',
    includeOpenToSideButton: false,
    filter: item => {
      const resource = (item as ResourcePick).resource;
      return !resource || (resource.scheme === 'backyard-file' && /\.html?$/i.test(resource.path));
    },
  };
  const [pick] = await quick.quickAccess.pick('', { enabledProviderPrefixes: [''], providerOptions }) ?? [];
  const resource = (pick as ResourcePick | undefined)?.resource;
  if (!resource) return;
  const file = workspaceFileSource(resource);
  if (file.gatewayId !== owner.gatewayId || file.workspaceId !== owner.workspaceId || !/\.html?$/i.test(resource.path)) {
    throw new Error('请选择当前工作区的 .html 或 .htm 文件');
  }
  return file.path;
}

CommandsRegistry.registerCommand(CHOOSE_BROWSER_HTML, (accessor, owner: WorkspaceOwner, route?: GatewayWorkspaceRequestTarget) =>
  chooseBrowserHtml(accessor.get(IQuickInputService), owner, route));

CommandsRegistry.registerCommand(OPEN_BROWSER_EDITOR, (accessor, owner: WorkspaceOwner, browserId: string, groupId?: number, route?: GatewayWorkspaceRequestTarget) => {
  const options: BrowserEditorOptions = { pinned: true, route };
  return accessor.get(IEditorService).openEditor(new BrowserEditorInput(owner, browserId), options, groupId);
});

interface BrowserEditorOptions extends IEditorOptions { route?: GatewayWorkspaceRequestTarget }

CommandsRegistry.registerCommand(BROWSE_BROWSER_CAPTURES, async (accessor, owner: WorkspaceOwner, route?: GatewayWorkspaceRequestTarget) => {
  const quick = accessor.get(IQuickInputService);
  const dialogs = accessor.get(IDialogService);
  const notifications = accessor.get(INotificationService);
  try {
    await browseBrowserCaptures(quick, dialogs, route ?? await gateway.resolveWorkspace(owner));
  } catch (error) { notifications.error(String(error)); }
});

interface BrowserCapture { id: string; uri: string; media_type: 'image/jpeg' | 'video/webm' }
interface BrowserCapturePage { items: BrowserCapture[]; before: string | null }

async function browseBrowserCaptures(quick: IQuickInputService, dialogs: IDialogService, workspace: WorkspaceRequestSelection): Promise<void> {
  const pick = quick.createQuickPick<IQuickPickItem>();
  const abort = new AbortController();
  const endpoint = '/api/v1/resources/browser-captures';
  const headers = workspaceHeader(workspace);
  let before: string | null = null;
  let pageBefore: string | null = null;
  let captures = new Map<string, BrowserCapture>();
  const workspaceKey = typeof workspace === 'string' ? workspace : workspaceRequestKey(workspace);
  const remove = { iconClass: ThemeIcon.asClassName(ThemeIcon.fromId('trash')), tooltip: '删除产物' };
  const read = async () => {
    const page = unwrapApiData(await requestJson<APIResponse<BrowserCapturePage>>(0, before ? `${endpoint}?before=${encodeURIComponent(before)}` : endpoint,
      { headers, signal: abort.signal }));
    if (abort.signal.aborted) return;
    captures = new Map(page.items.map(item => [item.id, item]));
    pageBefore = page.before;
    pick.items = [
      ...page.items.map(item => ({ id: item.id, label: item.id, description: item.media_type === 'video/webm' ? '录制' : '截图', buttons: [remove] })),
      ...(pageBefore ? [{ label: '下一页…', id: ':next', alwaysShow: true }] : []),
    ];
    pick.placeholder = pick.items.length ? '选择产物下载' : '没有更多截图或录制';
  };
  pick.title = '浏览器截图与录制';
  await new Promise<void>((resolve, reject) => {
    const perform = (task: () => Promise<void>) => {
      if (pick.busy) return;
      pick.busy = true;
      void task().catch(error => { if (!abort.signal.aborted) reject(error); }).finally(() => {
        if (!abort.signal.aborted) pick.busy = false;
      });
    };
    pick.onDidHide(() => { abort.abort(); resolve(); });
    pick.onDidAccept(() => {
      const id = pick.selectedItems[0]?.id;
      if (!id) return;
      perform(async () => {
        if (id === ':next') { before = pageBefore; await read(); return; }
        const item = captures.get(id);
        if (!item) throw new Error('浏览器产物已离开当前页');
        await getFileTransferHost().downloadWorkspaceFile(browserCaptureDownload(0, workspaceKey, item.uri));
        pick.hide();
      });
    });
    pick.onDidTriggerItemButton(({ item }) => {
      const id = item.id;
      const capture = id ? captures.get(id) : undefined;
      if (!capture) return;
      perform(async () => {
        if (!(await dialogs.confirm({ type: 'warning', message: '删除此浏览器产物？', detail: capture.id, primaryButton: '删除' })).confirmed) return;
        await requestJson<void>(0, `${endpoint}?${new URLSearchParams({ uri: capture.uri })}`, { method: 'DELETE', headers });
        if (!abort.signal.aborted) await read();
      });
    });
    pick.show();
    perform(read);
  }).finally(() => { abort.abort(); pick.dispose(); });
}

export class BrowserEditorInput extends EditorInput {
  static readonly ID = 'backyard.editor.browser';
  readonly resource: URI;
  route?: GatewayWorkspaceRequestTarget;

  constructor(readonly owner: WorkspaceOwner, readonly browserId: string) {
    super();
    this.resource = URI.from({ scheme: 'backyard-browser', authority: owner.gatewayId, path: `/${owner.workspaceId}/${browserId}` });
  }

  get typeId(): string { return BrowserEditorInput.ID; }
  override get editorId(): string { return BrowserEditorInput.ID; }
  override getName(): string { return t('workspace.runtime.browser'); }
  override matches(other: EditorInput | IUntypedEditorInput): boolean {
    return other instanceof BrowserEditorInput && this.resource.toString() === other.resource.toString();
  }
}

class BrowserEditorSerializer implements IEditorSerializer {
  canSerialize(editor: EditorInput): boolean { return editor instanceof BrowserEditorInput; }
  serialize(editor: EditorInput): string | undefined {
    if (!(editor instanceof BrowserEditorInput)) return undefined;
    return JSON.stringify([editor.owner.gatewayId, editor.owner.workspaceId, editor.browserId]);
  }
  deserialize(_instantiation: unknown, serialized: string): BrowserEditorInput | undefined {
    const value: unknown = JSON.parse(serialized);
    if (!Array.isArray(value) || value.length !== 3) return undefined;
    const [gatewayId, workspaceId, browserId] = value;
    if (typeof gatewayId !== 'string' || !gatewayId || typeof workspaceId !== 'string' || !workspaceId
      || typeof browserId !== 'string' || !/^browser_[a-z0-9]+$/.test(browserId)) return undefined;
    return new BrowserEditorInput({ gatewayId, workspaceId }, browserId);
  }
}

/** 已有 Browser 只卸载 attach，HTML 文件预览同时释放专属浏览器。 */
export class BrowserEditorPane extends EditorPane {
  static readonly ID = 'backyard.editor.browserPane';
  private container!: HTMLElement;
  private surface?: ReactSurface;
  private loading?: AbortController;

  constructor(group: IEditorGroup,
    @IInstantiationService private readonly instantiation: IInstantiationService, @ITelemetryService telemetry: ITelemetryService, @IThemeService themes: IThemeService,
    @IStorageService storage: IStorageService, @ILogService private readonly log: ILogService,
    @ITextFileService private readonly textFiles: ITextFileService,
    @INotificationService private readonly notifications: INotificationService,
    @ICommandService private readonly commands: ICommandService) {
    super(BrowserEditorPane.ID, group, telemetry, themes, storage);
  }

  protected override createEditor(parent: HTMLElement): void {
    this.container = parent.ownerDocument.createElement('section');
    this.container.style.cssText = 'height:100%;min-height:0;overflow:hidden';
    parent.append(this.container);
  }

  override async setInput(input: EditorInput, options: BrowserEditorOptions | undefined, context: IEditorOpenContext, token: CancellationToken): Promise<void> {
    this.clearInput();
    if (input instanceof BrowserEditorInput && options?.route) input.route = options.route;
    await super.setInput(input, options, context, token);
    if (this.input === input && !token.isCancellationRequested) this.mount();
  }

  override setOptions(options: BrowserEditorOptions | undefined): void {
    super.setOptions(options);
    const input = this.input;
    if (!(input instanceof BrowserEditorInput) || !options?.route || options.route.gateway_connection_id === input.route?.gateway_connection_id) return;
    input.route = options.route;
    this.release();
    this.mount();
  }

  protected override setEditorVisible(visible: boolean): void {
    super.setEditorVisible(visible);
    if (visible) this.mount();
    else this.release();
  }

  private mount(): void {
    const input = this.input;
    if (!this.isVisible() || this.surface) return;
    if (input instanceof HtmlPreviewInput) {
      this.surface = this.instantiation.createInstance(ReactSurface, this.container, productStyles, message => this.log.error(message));
      this.surface.render(<div style={{ height: '100%', display: 'flex', flexDirection: 'column' }}>
        <HtmlPreview workspace={input.workspace} path={input.path} editor={{ file: input.file, textFiles: this.textFiles }}
          onError={message => this.notifications.error(message)} />
      </div>);
      return;
    }
    if (!(input instanceof BrowserEditorInput)) return;
    const controller = new AbortController();
    this.loading = controller;
    const surface = this.instantiation.createInstance(ReactSurface, this.container, productStyles, message => this.log.error(message));
    this.surface = surface;
    surface.render(<ListFeedback kind="loading" message={t('workspace.runtime.browser') + '…'} />);
    const route = input.route;
    void this.resolve(input, controller.signal, route).then(tab => {
      if (controller.signal.aborted) return;
      surface.render(<div style={{ height: '100%', display: 'flex', flexDirection: 'column' }}>
        <WorkspaceRuntimePreviewArea tab={tab} onClose={async () => { await this.group.closeEditor(input); }} browserChrome="editor"
          browserWorkspaceTarget={route ?? workspaceRequestKey(input.owner)}
          onChooseBrowserHtml={() => this.commands.executeCommand<string | undefined>(CHOOSE_BROWSER_HTML, input.owner, route)}
          onBrowseBrowserCaptures={() => void this.commands.executeCommand(BROWSE_BROWSER_CAPTURES, input.owner, route)} />
      </div>);
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      surface.render(<ListFeedback kind="error" message={t('workspace.runtime.browserFailed') + '\n' + String(error)}
        retry={() => { this.release(); this.mount(); }} />);
    });
  }

  private async resolve(input: BrowserEditorInput, signal: AbortSignal, route?: GatewayWorkspaceRequestTarget): Promise<WorkspaceRuntimePreviewTab> {
    const key = route ?? await gateway.resolveWorkspace(input.owner, signal);
    signal.throwIfAborted();
    const resource = await getWorkspaceResource(0, key, input.browserId, signal);
    if (resource.kind !== 'browser' || resource.resource_id !== input.browserId || resource.status === 'deleted') {
      throw new Error('来源浏览器已删除或不再可用');
    }
    return {
      previewType: 'browser', browserId: input.browserId, path: input.resource.toString(), name: t('workspace.runtime.browser'),
      attachUrl: buildGatewayAttachUrl('browser', key, input.browserId, true),
    };
  }

  private release(): void {
    this.loading?.abort();
    this.loading = undefined;
    this.surface?.dispose();
    this.surface = undefined;
  }

  override clearInput(): void { this.release(); super.clearInput(); }
  override layout(dimension: Dimension): void { this.container.style.height = `${dimension.height}px`; }
  get activePageId(): string | undefined {
    return this.surface?.content.querySelector('iframe')?.contentDocument?.documentElement.dataset.activePageId || undefined;
  }

  override focus(): void { this.surface?.focus('iframe'); }
  override dispose(): void { this.release(); super.dispose(); }
}

Registry.as<IEditorPaneRegistry>(EditorExtensions.EditorPane).registerEditorPane(
  EditorPaneDescriptor.create(BrowserEditorPane, BrowserEditorPane.ID, t('workspace.runtime.browser')), [new SyncDescriptor(BrowserEditorInput), new SyncDescriptor(HtmlPreviewInput)],
);
Registry.as<IEditorFactoryRegistry>(EditorExtensions.EditorFactory).registerEditorSerializer(BrowserEditorInput.ID, BrowserEditorSerializer);
