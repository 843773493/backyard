import { t } from '../../../shared/core/i18n/index.js';
import { AbstractDebugAdapter } from '../../upstream/src/vs/workbench/contrib/debug/common/abstractDebugAdapter.js';
import { DisposableStore } from '../../upstream/src/vs/base/common/lifecycle.js';
import type { DebugModel } from '../../upstream/src/vs/workbench/contrib/debug/common/debugModel.js';
import type { IConfig, IDebugSession } from '../../upstream/src/vs/workbench/contrib/debug/common/debug.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { getGatewayToken, LIFECYCLE_REQUEST_TIMEOUT_MS, onGatewayTokenInvalidated, type HttpFailureContext } from '../../../web/src/api/http.js';
import { admitConnection, onConnectionInvalidated } from '../../../web/src/api/gateway/connectionDirectory.js';
import { waitForWorkspaceStartup } from '../workspace/workspaceContext.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import type { NodeDebugBindingSnapshotDTO } from '@backyard/protocol/json/workspace/v2/public';
import type { ThreadOwner } from '../workspace/agentApi.js';
import { scopedBreakpointSessionData } from './breakpoints.js';
import { withWorkspaceFileConnection, workspaceFileSource, workspaceFileUri } from '../workspace/workspaceFiles.js';

export type DebugTarget = Readonly<Pick<ThreadOwner, 'gatewayId' | 'workspaceId' | 'workspaceKey' | 'title' | 'gatewayConnectionId'>>;
export type DebugSelection = DebugTarget & (
  { source: 'thread'; sessionId: string; threadId: string }
  | { source: 'workspace'; configurationId: string }
);

export type PluginDebugLaunch = {
  launchId: string;
  owner: DebugSelection;
  debugger: Readonly<NodeDebugBindingSnapshotDTO>;
  rootUris: readonly string[];
  runId: string;
};

export type PluginDebugConfiguration = IConfig & { pluginDebug: PluginDebugLaunch };

export function launchContext(config: IConfig): PluginDebugLaunch {
  const context = (config as Partial<PluginDebugConfiguration>).pluginDebug;
  if (!context || context.debugger.registration_id !== config.pluginDebuggerRegistration
    || context.owner.gatewayId !== context.debugger.gateway_id || context.owner.workspaceId !== context.debugger.workspace_id
    || config.request !== 'attach' || !context.runId) {
    throw new Error(t('workbench.debug.launchContextInvalid'));
  }
  return context;
}

/** DAP 仅传输原 owner 的消息，序号、请求回调和事件排队复用原 adapter。 */
export class PluginDebugAdapter extends AbstractDebugAdapter {
  private socket: WebSocket | undefined;
  private stopped = false;
  private readonly lifetime = new AbortController();
  private releaseToken: (() => void) | undefined;
  private readonly context: PluginDebugLaunch;

  private readonly breakpointProjection = new Map<string, DebugProtocol.Breakpoint>();
  private readonly resources = new DisposableStore();

  constructor(private readonly session: IDebugSession, private readonly model: DebugModel) {
    super();
    this.context = launchContext(session.configuration);
    this.resources.add(model.onDidChangeBreakpoints(change => {
      if (change?.added?.some(point => 'originalUri' in point && point.originalUri.scheme === 'backyard-file') && this.breakpointProjection.size) {
        this.projectBreakpoints();
      }
    }));
  }

  private projectBreakpoints(): void {
    const { owner } = this.context;
    if (owner.source !== 'workspace') return;
    const data = scopedBreakpointSessionData(owner, owner.configurationId, this.breakpointProjection);
    if (data) this.model.setBreakpointSessionData(this.session.getId(), this.session.capabilities, data);
  }

  private rememberBreakpoint(value: { backyardBreakpointId: string; breakpoint: DebugProtocol.Breakpoint; reason?: string }): void {
    if (value.reason === 'removed') this.breakpointProjection.delete(value.backyardBreakpointId);
    else this.breakpointProjection.set(value.backyardBreakpointId, value.breakpoint);
  }

  async startSession(): Promise<void> {
    const { owner, runId } = this.context;
    // 启动已提交而 UI 被关闭时保留真实 run，不重放也不自动停止。
    if (this.stopped) throw new Error(t('workbench.debug.viewClosed'));
    const target = { gateway_id: owner.gatewayId, gateway_connection_id: owner.gatewayConnectionId };
    const deadline = performance.now() + LIFECYCLE_REQUEST_TIMEOUT_MS;
    const signal = AbortSignal.any([this.lifetime.signal, AbortSignal.timeout(LIFECYCLE_REQUEST_TIMEOUT_MS)]);
    const release = onConnectionInvalidated(0, target, () => {
      const reason = t('gateway.connections.accessChanged');
      this.lifetime.abort(new Error(reason));
      this.socket?.close(4009, reason);
    });
    this.resources.add({ dispose: release });
    signal.throwIfAborted();
    await admitConnection(0, target, true, signal);
    await waitForWorkspaceStartup({ ...target, workspace_id: owner.workspaceId }, signal, deadline);
    signal.throwIfAborted();
    const token = await getGatewayToken(0);
    signal.throwIfAborted();
    if (this.stopped) throw new Error(t('workbench.debug.viewClosed'));
    const url = new URL(`/api/v1/debug/node/runs/${encodeURIComponent(runId)}/dap`, location.href);
    url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
    const scope: Record<string, string> = owner.source === 'thread' ? { session_id: owner.sessionId, thread_id: owner.threadId }
      : { configuration_id: owner.configurationId };
    url.search = new URLSearchParams({ token, gateway_id: owner.gatewayId, workspace_id: owner.workspaceId, ...scope }).toString();
    if (owner.gatewayConnectionId) url.searchParams.set('gateway_connection_id', owner.gatewayConnectionId);
    const socket = this.socket = new WebSocket(url);
    this.releaseToken = onGatewayTokenInvalidated(0, () => socket.close(1000, 'Gateway 凭据已失效'));
    socket.addEventListener('message', event => {
      try {
        if (typeof event.data !== 'string') throw new Error(t('workbench.debug.jsonRequired'));
        const value: unknown = JSON.parse(event.data);
        const message = this.projectSources(value, true) as DebugProtocol.ProtocolMessage;
        if (message.type === 'event') {
          const { event, body } = message as DebugProtocol.Event;
          if (event === 'breakpoint' && typeof body?.backyardBreakpointId === 'string') {
            this.rememberBreakpoint(body);
            this.projectBreakpoints();
            // 原生 adapter 的数值 ID 与配置断点 ID 不同，不能落入通用增删逻辑。
            return;
          }
        }
        if (message.type === 'response') {
          const { command, success, body } = message as DebugProtocol.Response;
          if (success && command === 'configurationDone' && Array.isArray(body?.backyardBreakpoints)) {
            for (const point of body.backyardBreakpoints) this.rememberBreakpoint(point);
            this.projectBreakpoints();
          }
        }
        this.acceptMessage(message);
      } catch (error) {
        this._onError.fire(this.failure('websocket_receive', error instanceof Error ? error.message : String(error), error));
        socket.close(1002, 'DAP 消息无效');
      }
    });
    socket.addEventListener('close', event => {
      this.releaseToken?.(); this.releaseToken = undefined;
      release();
      // DAP 的帧、变量引用只在本次会话内有效。通过原生附加重新核实 run，不续发旧控制帧。
      if (!this.stopped) this._onError.fire(this.failure('websocket_closed',
        t('workbench.debug.connectionClosed', event.code, event.reason) + ' · ' + t('workbench.debug.attachRun') + ' ' + runId));
      this._onExit.fire(null);
    }, { once: true });
    await new Promise<void>((resolve, reject) => {
      const finish = (error?: Error) => { clearTimeout(timer); socket.removeEventListener('open', open); socket.removeEventListener('close', close); socket.removeEventListener('error', failed); error ? reject(error) : resolve(); };
      const open = () => finish();
      const close = (event: CloseEvent) => finish(this.failure('websocket_connect', t('workbench.debug.connectionNotOpened', event.code, event.reason)));
      const failed = () => finish(this.failure('websocket_connect', t('workbench.debug.connectionFailed')));
      const timer = setTimeout(() => { finish(this.failure('websocket_connect', t('workbench.debug.connectionTimeout'))); socket.close(); }, 30_000);
      socket.addEventListener('open', open, { once: true }); socket.addEventListener('close', close, { once: true }); socket.addEventListener('error', failed, { once: true });
    });
  }

  private failure(stage: string, message: string, cause?: unknown): Error & { context: HttpFailureContext } {
    const { owner, debugger: binding } = this.context;
    const context: HttpFailureContext = { source: { component: 'workbench' }, stage,
      target: { gateway_id: owner.gatewayId, workspace_id: owner.workspaceId, ...(owner.source === 'thread' ? { session_id: owner.sessionId, thread_id: owner.threadId } : {}),
        debugger_registration_id: binding.registration_id } };
    // 浏览器不提供 WebSocket 握手状态和响应头，只标明已知边界，不推断 Gateway／Backend 谁故障。
    return Object.assign(new Error(errorMessage(message), { cause }), { context });
  }

  sendMessage(message: DebugProtocol.ProtocolMessage): void {
    if (this.stopped || this.socket?.readyState !== WebSocket.OPEN) throw this.failure('websocket_send', t('workbench.debug.connectionUnavailable'));
    if (message.type === 'request') {
      const request = message as DebugProtocol.Request;
      if (['continue', 'next', 'stepIn', 'stepOut', 'evaluate'].includes(request.command)) {
        // 以原生控件已观察的停止为准，而不是提前到达 WebSocket 的下一次停止。
        const threadId: unknown = request.arguments?.threadId;
        const thread = typeof threadId === 'number' ? this.session.getThread(threadId)
          : this.session.getAllThreads().find(candidate => candidate.stopped);
        const observed = thread?.stoppedDetails as { backyardPauseGeneration?: number } | undefined;
        const scoped: DebugProtocol.Request = { ...request,
          arguments: { ...request.arguments, backyardPauseGeneration: observed?.backyardPauseGeneration } };
        message = scoped;
      }
    }
    this.socket.send(JSON.stringify(this.projectSources(message, false)));
  }

  private projectSources(value: unknown, incoming: boolean, source = false): unknown {
    if (Array.isArray(value)) return value.map(entry => this.projectSources(entry, incoming, source));
    if (!value || typeof value !== 'object') return value;
    return Object.fromEntries(Object.entries(value).map(([key, item]) => {
      if (source && key === 'path' && typeof item === 'string') {
        if (incoming) {
          if (!item.startsWith('backyard://')) throw new Error(t('workbench.debug.sourceUriRequired'));
          const root = this.context.rootUris.find(root => item === root || item.startsWith(root + '/'));
          if (!root) throw new Error(t('workbench.debug.sourceRootMismatch'));
          const owner = this.context.owner;
          const resource = withWorkspaceFileConnection(workspaceFileUri(owner, item, root), owner.gatewayConnectionId);
          return [key, resource.toString()];
        }
        const file = workspaceFileSource(URI.parse(item));
        if (file.gatewayId !== this.context.owner.gatewayId || file.workspaceId !== this.context.owner.workspaceId) throw new Error(t('workbench.debug.breakpointOwnerMismatch'));
        return [key, file.path];
      }
      return [key, this.projectSources(item, incoming, key === 'source' || key === 'sources')];
    }));
  }

  async stopSession(): Promise<void> {
    this.stopped = true;
    this.lifetime.abort();
    this.releaseToken?.(); this.releaseToken = undefined;
    const socket = this.socket;
    if (!socket || socket.readyState === WebSocket.CLOSED) return;
    await new Promise<void>((resolve, reject) => {
      const closed = () => { clearTimeout(timer); resolve(); };
      const timer = setTimeout(() => {
        socket.removeEventListener('close', closed);
        reject(this.failure('websocket_close', t('workbench.debug.closeTimeout')));
      }, 5_000);
      socket.addEventListener('close', closed, { once: true });
      socket.close(1000, '调试界面断开');
    });
  }

  override dispose(): void {
    this.stopped = true;
    this.lifetime.abort();
    this.releaseToken?.(); this.releaseToken = undefined;
    this.resources.dispose();
    this.breakpointProjection.clear();
    this.socket?.close(1000, '调试界面释放');
    super.dispose();
  }
}
