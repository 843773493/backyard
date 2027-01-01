import { observationFailure } from '../../../web/src/api/stream/realtime.js';
import { HttpRequestError } from '../../../web/src/api/http.js';
import { t } from '../../../shared/core/i18n/index.js';
import {
  watchMcpCatalog, cancelMcpOperation, getMcpCatalog, listMcpOperations, submitMcpOperation,
  type McpConnectionOperationDTO, type McpServerDTO,
} from '../../../web/src/api/mcpConnections.js';
import type { McpServiceReferenceDTO, McpServiceRouteDTO, McpServerListResponseDTO } from '@backyard/protocol/json/workspace/v2/public';
import type { GatewayWorkspaceRequestTarget } from '../../../web/src/api/workspaceIdentity.js';
import { authorizeMcpInWindow } from './authorizationWindow.js';
import type { PluginRuntimeStatusDTO } from '@backyard/protocol/json/gateway/v2/service_plugin';
import { CancellationError } from '../../upstream/src/vs/base/common/errors.js';

export type McpWorkspaceRequestTarget = GatewayWorkspaceRequestTarget & { backend_id?: string };
export const mcpCatalogKey = (target: McpWorkspaceRequestTarget) =>
  JSON.stringify([target.gateway_id, target.workspace_id, target.backend_id ?? null, target.gateway_connection_id ?? null]);

export interface McpCatalogSnapshot {
  catalog?: McpServerListResponseDTO;
  operations: readonly McpConnectionOperationDTO[];
  error?: unknown;
  actionError?: unknown;
}

export const pendingMcpOperation = (operation: McpConnectionOperationDTO | undefined) =>
  operation !== undefined && ['pending', 'waiting_user', 'verifying'].includes(operation.status);

/** 只保存原 owner 的完整回执；不维护第二份配置、连接或目录事实。 */
export class WorkspaceMcpCatalog {
  readonly target: McpWorkspaceRequestTarget;
  readonly key: string;
  snapshot: McpCatalogSnapshot = { operations: [] };
  // 运行状态来自 Gateway 原 SSE；与工作区连接目录分开，断开连接不改变插件实例。
  pluginRuntime?: { snapshot?: PluginRuntimeStatusDTO; error?: unknown };
  private operationsObserved = false;
  private generation = 0;
  private busy = false;
  private observation?: AbortController;
  private baseline?: ReturnType<typeof Promise.withResolvers<void>>;
  private reading?: { promise: Promise<void>; refresh: boolean };
  private readonly controller = new AbortController();

  constructor(target: McpWorkspaceRequestTarget, readonly label: string, private readonly changed: () => void,
    private readonly selectRoute?: (service: McpServiceReferenceDTO, signal: AbortSignal) => Promise<McpServiceRouteDTO>) {
    this.target = Object.freeze({ ...target });
    this.key = mcpCatalogKey(this.target);
  }

  observe(enabled: boolean): void {
    if (!enabled) {
      this.observation?.abort(); this.observation = undefined; this.operationsObserved = false;
      this.baseline?.reject(new CancellationError()); this.baseline = undefined;
      return;
    }
    if (this.observation || this.controller.signal.aborted) return;
    const controller = this.observation = new AbortController();
    void watchMcpCatalog(0, this.target, controller.signal, {
      disconnected: () => {
        this.operationsObserved = false;
        this.changed();
      },
      servers: catalog => {
        if (controller.signal.aborted) return;
        ++this.generation;
        const visible = new Set(catalog.data.map(server => server.server_id));
        this.snapshot = { ...this.snapshot, catalog, error: undefined,
          operations: this.snapshot.operations.filter(operation => visible.has(operation.server_id)) };
        this.changed();
      },
      operations: ({ data }) => {
        if (controller.signal.aborted) return;
        this.operationsObserved = true;
        ++this.generation;
        this.snapshot = { ...this.snapshot, operations: data.filter(operation => this.server(operation.server_id)), error: undefined };
        this.changed();
        this.baseline?.resolve(); this.baseline = undefined;
      },
      operation: ({ data }) => {
        if (!controller.signal.aborted && data) this.updateOperation(data);
      },
    }).catch(error => {
      if (!controller.signal.aborted) {
        // changed 会同步重算订阅需求。保留已停止的观察，直到显式刷新成功或视图重新打开。
        controller.abort();
        this.operationsObserved = false;
        this.baseline?.reject(error); this.baseline = undefined;
        if (observationFailure(error).category === 'denied') {
          ++this.generation;
          this.snapshot = { operations: [], error };
        } else this.snapshot = { ...this.snapshot, error };
        this.changed();
      }
    });
  }

  private updateOperation(operation: McpConnectionOperationDTO): void {
    if (!this.server(operation.server_id)) return;
    ++this.generation;
    this.snapshot = { ...this.snapshot, error: undefined,
      operations: [operation, ...this.snapshot.operations.filter(item => item.server_id !== operation.server_id)] };
    this.changed();
  }

  server(serverId: string): McpServerDTO | undefined { return this.snapshot.catalog?.data.find(server => server.server_id === serverId); }
  operation(serverId: string): McpConnectionOperationDTO | undefined { return this.snapshot.operations.find(operation => operation.server_id === serverId); }
  get pending(): boolean { return this.snapshot.operations.some(pendingMcpOperation); }
  get needsAuthorization(): boolean | undefined {
    const { error, operations } = this.snapshot;
    if (error instanceof HttpRequestError && [401, 403, 404, 410].includes(error.status)) return false;
    if (!this.operationsObserved || error) return undefined;
    return operations.some(operation => operation.action === 'connect' && operation.status === 'waiting_user');
  }
  get isBusy(): boolean { return this.busy; }

  readForSearch(): Promise<void> {
    if (!this.observation || this.observation.signal.aborted || this.snapshot.error) return this.refresh();
    if (this.operationsObserved) return Promise.resolve();
    this.baseline ??= Promise.withResolvers<void>();
    return this.baseline.promise;
  }

  refresh({ refresh = false }: { refresh?: boolean } = {}): Promise<void> {
    if (this.controller.signal.aborted) return Promise.reject(new Error(t('workbench.mcp.workspaceRemoved')));
    if (this.reading) {
      if (!refresh || this.reading.refresh) return this.reading.promise;
      // 被动读取无论成功与否，显式刷新都要在其后真正访问原 owner；并发刷新由下一次 reading 归并。
      return this.reading.promise.then(() => this.refresh({ refresh: true }), () => this.refresh({ refresh: true }));
    }
    const promise = this.read(this.generation, refresh).finally(() => { if (this.reading?.promise === promise) this.reading = undefined; });
    this.reading = { promise, refresh };
    return promise;
  }

  private async read(generation: number, refresh: boolean): Promise<void> {
    try {
      const [catalog, operations] = await Promise.all([
        getMcpCatalog(0, this.target, { refresh, signal: this.controller.signal }), listMcpOperations(0, this.target, this.controller.signal),
      ]);
      if (generation !== this.generation || this.controller.signal.aborted) return;
      if (refresh && this.observation?.signal.aborted) this.observation = undefined;
      this.snapshot = { catalog, operations, actionError: this.snapshot.actionError };
      this.changed();
    } catch (error) {
      if (generation !== this.generation || this.controller.signal.aborted) return;
      this.snapshot = { ...this.snapshot, error };
      this.changed();
      throw error;
    }
  }

  async act(serverId: string, action: 'connect' | 'disconnect' | 'authorize' | 'cancel'): Promise<McpConnectionOperationDTO> {
    if (this.controller.signal.aborted) throw new Error(t('workbench.mcp.workspaceRemoved'));
    if (this.busy) throw new Error(t('workbench.mcp.requestBusy'));
    if (!this.server(serverId)) throw new Error(t('workbench.mcp.catalogServerRemoved'));
    this.busy = true;
    ++this.generation;
    this.snapshot = { ...this.snapshot, actionError: undefined };
    this.changed();
    const operation = this.operation(serverId);
    let failure: unknown;
    let result: McpConnectionOperationDTO | undefined;
    try {
      if (action === 'authorize' || action === 'cancel') {
        if (!operation || !pendingMcpOperation(operation)) throw new Error(t('workbench.mcp.noPendingOperation'));
        result = action === 'authorize'
          ? await authorizeMcpInWindow(0, this.target, operation, this.controller.signal)
          : await cancelMcpOperation(0, this.target, operation.operation_id, this.controller.signal);
      } else {
        const original = this.server(serverId);
        const service = original?.service;
        let route: McpServiceRouteDTO | undefined;
        if (action === 'connect' && service && service.gateway_id !== this.target.gateway_id) {
          if (!this.selectRoute) throw new Error(t('workbench.mcp.noPluginService'));
          route = await this.selectRoute(service, this.controller.signal);
          const current = this.server(serverId);
          if (current?.registration_id !== original.registration_id || current?.service?.gateway_id !== service.gateway_id ||
            current.service.package_version !== service.package_version) throw new Error(t('workbench.mcp.targetChanged'));
        }
        result = await submitMcpOperation(0, this.target, serverId, action, this.controller.signal, route);
      }
      if (!this.controller.signal.aborted && this.operation(serverId) === operation) this.updateOperation(result);
    } catch (error) {
      failure = error;
      if (!this.controller.signal.aborted) {
        this.snapshot = { ...this.snapshot, actionError: error };
        this.changed();
      }
    }
    try {
      if (this.controller.signal.aborted) throw new CancellationError();
      // 成功回执和目录事件各自收敛；失败才向原 owner 对账。
      if (failure !== undefined) {
        try {
          await this.reading?.promise;
        } catch (error) {
          failure = new AggregateError([failure, error], t('workbench.mcp.operationAndReadFailed'));
        }
        try {
          await this.refresh();
        } catch (error) {
          failure = new AggregateError([failure, error], t('workbench.mcp.operationAndRefreshFailed'));
        }
      }
      if (this.controller.signal.aborted) throw new CancellationError();
    } finally {
      this.busy = false;
      if (!this.controller.signal.aborted) this.changed();
    }
    if (failure !== undefined || !result) throw failure;
    return result;
  }

  dispose(): void {
    if (this.controller.signal.aborted) return;
    ++this.generation; this.controller.abort(); this.observe(false);
    this.snapshot = { ...this.snapshot, error: t('workbench.mcp.workspaceRemoved') }; this.changed();
  }
}
