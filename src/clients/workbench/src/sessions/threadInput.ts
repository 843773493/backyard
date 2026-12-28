import { EditorInput } from '../../upstream/src/vs/workbench/common/editor/editorInput.js';
import { t } from '../../../shared/core/i18n/index.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import { MutableDisposable, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { Codicon } from '../../upstream/src/vs/base/common/codicons.js';
import { IEditorSerializer, IUntypedEditorInput, isResourceEditorInput, Verbosity } from '../../upstream/src/vs/workbench/common/editor.js';
import { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { gateway, type ThreadOwner } from '../workspace/agentApi.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { gatewayWorkspaceKey, requireGatewayWorkspaceRequestTarget, workspaceRequestKey } from '../../../web/src/api/workspaceIdentity.js';
import { ModelPlanDirectory } from '../../../web/src/api/workspaceDirectories.js';
import { compareSessionMetadata } from '../../../web/src/state/session/sessions.js';
import type { IResourceEditorInput } from '../../upstream/src/vs/platform/editor/common/editor.js';
import type { GatewayWorkspace, Session, WebUiLayoutSettings } from '../../../web/src/types/backend.js';
import type { TurnAttachmentDTO } from '@backyard/protocol/json/workspace/v2/public';
import { threadAttention } from './threadAttention.js';

import type { ThreadEditorOptions } from './threadPane.js';

export function threadOpenOptions(connectionId: string | undefined, options: ThreadEditorOptions): ThreadEditorOptions {
  return connectionId ? { ...options, backyardConnectionId: connectionId, forceReload: true } : options;
}

export type ThreadResourceTab = 'files' | 'tasks' | 'connections' | 'threads' | 'teams' | 'debug';
interface ThreadViewState {
  resourcesVisible: boolean;
  resourceTab: ThreadResourceTab;
  selectedAttachment?: TurnAttachmentDTO;
  resourceRatio: number;
  fileTreeWidth?: number;
  filePreviewLayout: WebUiLayoutSettings;
  fileTreeExpandedPaths: string[];
}

type ThreadTarget = Omit<ThreadOwner, 'workspaceKey' | 'title' | 'gatewayConnectionId'>;
interface StoredThread {
  version: 2;
  target: ThreadTarget;
  connection?: { entry: string; id: string; registrationId: string };
  title: string;
  viewState: ThreadViewState;
}
interface ResolvedThreadOwner {
  owner: ThreadOwner;
  workspaces: GatewayWorkspace[];
}

/** 缺失归属的旧展示记录仍可关闭／移除，不向当前 Gateway 猜测请求。 */
export class UnavailableThreadInput extends EditorInput {
  readonly resource = undefined;
  constructor(readonly stored: unknown, readonly reason: string, private readonly title: string) { super(); }
  get typeId(): string { return ThreadInput.ID; }
  override get editorId(): string { return ThreadInput.ID; }
  override getName(): string { return this.title; }
  override getIcon() { return Codicon.commentDiscussion; }
}

export class ThreadInput extends EditorInput {
  private static readonly routeChanges = new Emitter<ThreadInput>();
  static readonly onDidChangeRoute = ThreadInput.routeChanges.event;

  selectConnection(connectionId: string): void {
    if (this.owner.gatewayConnectionId === connectionId && this.connectionCurrent) return;
    this.modelPlanObservation.clear();
    this.presentationGateway = undefined;
    this.owner.gatewayConnectionId = connectionId;
    this.binding = ThreadInput.currentBinding(this.owner);
    ThreadInput.routeChanges.fire(this);
    this.refreshLabelState();
  }
  static readonly ID = 'backyard.editor.thread';
  readonly resource: URI;
  restorable = true;
  resourcesVisible = false;
  resourceTab: ThreadResourceTab = 'files';
  selectedAttachment?: TurnAttachmentDTO;
  resourceRatio = 0.42;
  fileTreeWidth?: number;
  filePreviewLayout: WebUiLayoutSettings = {};
  fileTreeExpandedPaths: string[] = [];
  // 仅在这个编辑器存活期间保留任务位置，分屏和重启均不复制任务详情。
  readonly taskReading: { taskId?: string; history?: string[] } = {};
  private resolving?: Promise<ResolvedThreadOwner>;
  private readonly outlineChanges = this._register(new Emitter<void>());
  readonly onDidChangeOutline = this.outlineChanges.event;
  private readonly taskRequests = this._register(new Emitter<{ taskId: string; groupId: number }>());
  readonly onDidRequestTask = this.taskRequests.event;
  revealTask(taskId: string, groupId: number): void { this.taskRequests.fire({ taskId, groupId }); }
  private outlineTail?: string;
  updateOutlineTail(id?: string, status?: string): void {
    const value = JSON.stringify([id, status]);
    if (this.outlineTail === value) return;
    const initialized = this.outlineTail !== undefined;
    this.outlineTail = value;
    if (initialized) this.outlineChanges.fire();
  }
  private readonly sessionUpdates = this._register(new Emitter<Session>());
  private readonly modelPlanObservation = this._register(new MutableDisposable());
  readonly onDidRefreshSession = this.sessionUpdates.event;
  private refreshedSession?: Session;
  private presentationGateway?: string;
  private labelState: ReturnType<typeof threadAttention.labelState>;
  constructor(readonly owner: ThreadOwner, private binding?: StoredThread['connection']) {
    super();
    this.binding ??= ThreadInput.currentBinding(this.owner);
    this.resource = ThreadInput.resourceForOwner(owner);
    this.labelState = threadAttention.labelState(this.resource.toString(), owner);
    this._register(threadAttention.onDidChange(() => this.refreshLabelState()));
    this._register({ dispose: onGatewayTokenInvalidated(0, reason => {
      if (reason === 'refresh') return;
      this.presentationGateway = undefined;
      this.modelPlanObservation.clear();
    }) });
    this._register({ dispose: workspaceContext.subscribe(() => {
      if (this.presentationGateway !== workspaceContext.getSnapshot().gatewayId) this.presentationGateway = undefined;
      this._onDidChangeLabel.fire();
    }) });
  }
  /** 显式连接是编辑器的选择，既不改变资源身份，也不能交给同名的新登记。 */
  static currentBinding(owner: ThreadOwner): StoredThread['connection'] {
    const id = owner.gatewayConnectionId;
    if (!id) return;
    const { gatewayId: entry, workspaces } = workspaceContext.getSnapshot();
    const workspace = workspaces.find(item => item.gateway_id === owner.gatewayId && item.workspace_id === owner.workspaceId);
    const registrationId = workspace?.remote_gateways.find(route => route.gateway_connection_id === id)?.registration_id;
    return entry && registrationId ? { entry, id, registrationId } : undefined;
  }
  get connection(): StoredThread['connection'] { return this.binding; }
  get connectionCurrent(): boolean {
    if (!this.owner.gatewayConnectionId) return true;
    const current = ThreadInput.currentBinding(this.owner);
    return !!current && current.entry === this.binding?.entry && current.id === this.binding.id
      && current.registrationId === this.binding.registrationId;
  }
  static resourceForOwner(owner: ThreadTarget): URI {
    return URI.from({ scheme: 'backyard-thread', authority: owner.gatewayId,
      path: `/${owner.workspaceId}/${owner.sessionId}/${owner.threadId}` });
  }
  static ownerFromResource(resource: URI): Omit<ThreadOwner, 'workspaceKey' | 'title' | 'gatewayConnectionId'> {
    const [workspaceId, sessionId, threadId, extra] = resource.path.slice(1).split('/');
    if (resource.scheme !== 'backyard-thread' || !resource.authority || !workspaceId || !sessionId || !threadId
      || extra !== undefined || resource.query || resource.fragment) throw new Error(t('thread.restore.invalidResource'));
    return { gatewayId: resource.authority, workspaceId, sessionId, threadId };
  }
  static fromResource(resource: URI, title?: string, viewState?: object): ThreadInput {
    const owner = ThreadInput.ownerFromResource(resource);
    const input = new ThreadInput({ ...owner, workspaceKey: '', title: title ?? owner.threadId });
    input.restoreViewState(viewState);
    return input;
  }
  async resolveOwner(): Promise<ResolvedThreadOwner> {
    if (!this.resolving) {
      const controller = new AbortController();
      let gatewayId = workspaceContext.getSnapshot().gatewayId;
      const invalidate = () => controller.abort(new Error(t('quickAccess.resource.identityChanged')));
      const releaseToken = onGatewayTokenInvalidated(0, reason => { if (reason !== 'refresh') invalidate(); });
      const releaseGateway = workspaceContext.subscribe(() => {
        const current = workspaceContext.getSnapshot().gatewayId;
        // 冷启动的首次身份发布不是切换；发布后即冻结，包括离开后又切回。
        if (gatewayId && current !== gatewayId) invalidate();
        else gatewayId = current;
      });
      this.resolving = gateway.workspaces(false, controller.signal).then(({ items }) => {
        controller.signal.throwIfAborted();
        const workspace = requireGatewayWorkspaceRequestTarget(items, this.owner);
        const id = this.owner.gatewayConnectionId;
        if (id) {
          if (!this.binding) {
            this.binding = ThreadInput.currentBinding(this.owner);
            if (this.binding) ThreadInput.routeChanges.fire(this);
          }
          if (!this.connectionCurrent) throw new Error(t('quickAccess.resource.identityChanged'));
        }
        this.owner.workspaceKey = gatewayWorkspaceKey(workspace);
        return { owner: this.owner, workspaces: items };
      }).finally(() => { releaseToken(); releaseGateway(); this.resolving = undefined; });
    }
    return this.resolving;
  }
  get typeId(): string { return ThreadInput.ID; }
  override get editorId(): string { return ThreadInput.ID; }
  override getName(): string { return this.owner.title; }
  private refreshLabelState(): void {
    const current = this.labelState;
    const next = threadAttention.labelState(this.resource.toString(), this.owner);
    if (current.hasChildren === next.hasChildren && current.unread === next.unread && current.questions === next.questions && current.running === next.running
      && current.descendantUnread === next.descendantUnread && current.descendantRunning === next.descendantRunning) return;
    this.labelState = next;
    this._onDidChangeLabel.fire();
  }
  override getIcon() { return this.labelState.hasChildren ? Codicon.commentDiscussion : Codicon.comment; }
  get activity() {
    const { unread, questions, running, descendantUnread, descendantRunning } = this.labelState;
    return { unread: unread || questions > 0 || descendantUnread, running: running || descendantRunning };
  }
  get activityDescription(): string {
    const { unread, questions, running, descendantUnread, descendantRunning } = this.labelState;
    return [
      unread && t('thread.attention.newReply'),
      questions > 0 && t('composer.questions.count', questions),
      running && t('navigation.activity.running'),
      descendantUnread && t('navigation.activity.unreadInside'),
      descendantRunning && t('navigation.activity.runningInside'),
    ].filter(Boolean).join(' · ');
  }
  override getLabelExtraClasses(): string[] {
    const classes = [threadAttention.tabKeyClass(this.resource.toString())];
    const { unread, running } = this.activity;
    if (unread) classes.push('session-status-unread');
    if (running) classes.push('session-status-running');
    return classes;
  }
  override getAriaLabel(): string {
    return [this.getName(), this.activityDescription].filter(Boolean).join(', ');
  }
  get latestSession(): Session | undefined { return this.refreshedSession; }
  observeModelPlans(): void {
    if (this.modelPlanObservation.value) return;
    // 标签保留共享方案目录，切换编辑器时 React 卸载不会丢掉这份订阅。
    const directory = ModelPlanDirectory.forWorkspace(0, workspaceRequestKey(this.owner));
    this.modelPlanObservation.value = toDisposable(directory.subscribe(() => {}));
  }
  rememberPresentation(session: Session, gatewayId: string): void {
    this.refreshSession(session);
    this.presentationGateway = gatewayId;
  }
  getPresentation() {
    const { gatewayId, workspaces, settings, error } = workspaceContext.getSnapshot();
    if (!this.restorable || !this.latestSession || !settings || error || !gatewayId || this.presentationGateway !== gatewayId || !this.connectionCurrent
      || !workspaces.some(workspace => gatewayWorkspaceKey(workspace) === this.owner.workspaceKey)) return undefined;
    return { session: this.latestSession, workspaces, settings, browserViewScope: gatewayId };
  }
  refreshSession(session: Session): void {
    if (this.rememberSession(session)) this.sessionUpdates.fire(session);
  }
  rememberSession(session: Session): boolean {
    if (this.refreshedSession && compareSessionMetadata(this.refreshedSession, session) >= 0) return false;
    this.refreshedSession = session;
    if (this.owner.threadId === session.thread_id && this.owner.title !== session.title) {
      this.owner.title = session.title;
      this._onDidChangeLabel.fire();
    }
    return true;
  }
  refreshChildTitle(title: string): void {
    if (this.owner.title === title) return;
    this.owner.title = title;
    this._onDidChangeLabel.fire();
  }
  override getDescription(_verbosity?: Verbosity): string | undefined {
    return workspaceContext.getSnapshot().workspaces.find(workspace =>
      gatewayWorkspaceKey(workspace) === gatewayWorkspaceKey(this.owner))?.name;
  }
  override getTitle(verbosity = Verbosity.MEDIUM): string {
    if (verbosity === Verbosity.SHORT) return this.getName();
    const activity = verbosity === Verbosity.LONG ? this.activityDescription : undefined;
    return [this.getName(), this.getDescription(), activity, this.resource.toString()].filter(Boolean).join('\n');
  }
  override copy(): ThreadInput {
    // 原版分屏复制输入；每个组持有自己的展示态，业务 owner 保持相同。
    const input = new ThreadInput({ ...this.owner }, this.connection);
    input.restorable = this.restorable;
    input.restoreViewState(structuredClone(this.getViewState()));
    return input;
  }
  getViewState(): ThreadViewState {
    return { resourcesVisible: this.resourcesVisible, resourceTab: this.resourceTab, selectedAttachment: this.selectedAttachment, resourceRatio: this.resourceRatio,
      fileTreeWidth: this.fileTreeWidth, filePreviewLayout: this.filePreviewLayout, fileTreeExpandedPaths: this.fileTreeExpandedPaths };
  }
  restoreViewState(viewState: object | undefined): void {
    const state = viewState as Partial<ThreadViewState> | undefined;
    this.resourcesVisible = state?.resourcesVisible ?? false;
    const tab = state?.resourceTab;
    this.resourceTab = tab && (['files', 'tasks', 'connections', 'threads', 'teams', 'debug'] as const).includes(tab) ? tab : 'files';
    this.selectedAttachment = state?.selectedAttachment;
    this.resourceRatio = state?.resourceRatio ?? 0.42;
    this.fileTreeWidth = state?.fileTreeWidth;
    this.filePreviewLayout = state?.filePreviewLayout ?? {};
    this.fileTreeExpandedPaths = state?.fileTreeExpandedPaths ?? [];
  }
  override toUntyped(): IResourceEditorInput {
    return { resource: this.resource, label: this.getName(), options: { override: ThreadInput.ID, viewState: this.getViewState() } };
  }
  override matches(other: EditorInput | IUntypedEditorInput): boolean {
    const resource = other instanceof ThreadInput ? other.resource : isResourceEditorInput(other) ? other.resource : undefined;
    return resource?.toString() === this.resource.toString();
  }
}

export class ThreadSerializer implements IEditorSerializer {
  canSerialize(input: EditorInput): input is ThreadInput | UnavailableThreadInput {
    return input instanceof UnavailableThreadInput || input instanceof ThreadInput && input.restorable
      && (!input.owner.gatewayConnectionId || !!input.connection);
  }
  serialize(input: EditorInput): string | undefined {
    if (!this.canSerialize(input)) return undefined;
    if (input instanceof UnavailableThreadInput) return JSON.stringify({ version: 2, unavailable: input.stored, reason: input.reason, title: input.getName() });
    const { gatewayId, workspaceId, sessionId, threadId, title } = input.owner;
    const stored: StoredThread = { version: 2, target: { gatewayId, workspaceId, sessionId, threadId },
      connection: input.connection, title, viewState: input.getViewState() };
    return JSON.stringify(stored);
  }
  deserialize(_instantiation: IInstantiationService, serialized: string): ThreadInput | UnavailableThreadInput {
    let parsed: unknown;
    try { parsed = JSON.parse(serialized); }
    catch (error) {
      if (!(error instanceof SyntaxError)) throw error;
      return new UnavailableThreadInput(serialized, t('thread.restore.invalidJson', error.message), t('thread.restore.unavailableTitle'));
    }
    // 原生组恢复会调用此 serializer；损坏的一条记录不能使整组恢复失败。
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return new UnavailableThreadInput(parsed, t('thread.restore.objectRequired'), t('thread.restore.unavailableTitle'));
    }
    const data = parsed as Partial<StoredThread> & { unavailable?: unknown; reason?: string; owner?: ThreadOwner };
    const title = typeof data.title === 'string' && data.title ? data.title
      : typeof data.owner?.title === 'string' && data.owner.title ? data.owner.title : t('thread.restore.unavailableTitle');
    // 缺少来源的旧记录保留原件；显式导入恢复材料也不能猜当前 Gateway。
    if (data.version === undefined && data.owner) return new UnavailableThreadInput(data,
      t('thread.restore.gatewayUnconfirmed'), title);
    if (data.version !== 2) return new UnavailableThreadInput(data, t('thread.restore.unsupportedVersion', String(data.version)), title);
    if (Object.hasOwn(data, 'unavailable')) return new UnavailableThreadInput(data.unavailable, data.reason ?? t('thread.restore.unavailableReason'), title);
    if (!data.target || Object.values(data.target).some(value => typeof value !== 'string' || !value.trim())
      || !data.target.gatewayId || !data.target.workspaceId || !data.target.sessionId || !data.target.threadId) {
      return new UnavailableThreadInput(data, t('thread.restore.ownerMissing'), title);
    }
    const connection = data.connection;
    if (connection !== undefined && (!connection || [connection.entry, connection.id, connection.registrationId]
      .some(value => typeof value !== 'string' || !value.trim()))) {
      return new UnavailableThreadInput(data, t('quickAccess.resource.identityChanged'), title);
    }
    const { gatewayId, workspaceId, sessionId, threadId } = data.target;
    const input = new ThreadInput({ gatewayId, workspaceId, sessionId, threadId,
      ...(connection && { gatewayConnectionId: connection.id }), title, workspaceKey: '' }, connection);
    input.restoreViewState(data.viewState);
    return input;
  }
}
