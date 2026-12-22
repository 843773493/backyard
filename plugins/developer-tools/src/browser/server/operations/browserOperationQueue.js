import { nowIso } from "../url.js";
import {
  BrowserToolTimeoutError, DEFAULT_OPERATION_DRAIN_TIMEOUT_MS, drainBrowserExecutions,
} from "../browserRuntime.js";

/**
 * @typedef {object} BrowserOperationOptions
 * @property {string} actor 操作发起者。
 * @property {string} action 操作名称。
 * @property {boolean} [visible] 可见性标记；仅串行队列据此发布并持久化操作状态。
 * @property {boolean} [interactive] 用户交互标记；是否并发由执行入口决定。
 * @property {{ action: string, source: object, pageId?: string, generation?: string }} [activity] 已准入的脱敏活动。
 * @property {number} transportOwnerRevision 接纳操作时冻结的传输授权版本，仅用于撤权检查。
 * @property {{ transportOwnerRevision: number }} [transportGrant] WebSocket 原连接授权，范围撤权时仅续准仍合法的连接。
 */

export class BrowserOperationQueue {
  /**
   * @param {{browserSession: import("../browserSession.js").BrowserSession, operationRevision?: number}} options
   * browserSession是浏览器资源宿主，不是聊天会话或传输授权版本。
   */
  constructor({ browserSession, operationRevision = 0 }) {
    this.browserSession = browserSession;
    // 已分配的最大操作序号；排队时递增，与传输授权版本及完成顺序无关。
    this.operationRevision = Number(operationRevision || 0);
    /** @type {Promise<void>} 仅串行操作的尾部；无论前项成功或失败，后项都可进入。 */
    this.serialOperationTail = Promise.resolve();
    /** @type {Map<Promise<unknown>, BrowserOperationOptions["transportGrant"]>} 未结束的执行及其原连接授权。 */
    this.acceptedOperationExecutions = new Map();
  }

  /** @param {BrowserOperationOptions} options */
  async enqueue(options, callback) {
    return await this.submit(options, callback, true);
  }

  /** @param {BrowserOperationOptions} options */
  async runConcurrent(options, callback) {
    return await this.submit(options, callback, false);
  }

  async submit({ actor, action, visible = true, interactive = false, transportOwnerRevision, transportGrant, activity }, callback, serial) {
    const operation = this.createOperation({ actor, action, visible, interactive });
    const assertAuthorized = () => this.assertTransportOwnerRevision(transportGrant?.transportOwnerRevision ?? transportOwnerRevision);
    const execute = async () => {
      let started = false;
      let dispatched = false;
      let outcome;
      try {
        assertAuthorized();
        await this.browserSession.prepareForOperation({ actor, action });
        this.browserSession.beginOperation(operation);
        started = true;
        operation.started_at = nowIso();
        if (serial && visible) {
          this.browserSession.record.active_operation = operation;
          this.browserSession.emit("state", this.browserSession.snapshot());
        }
        const activityRow = await this.beginActivity(operation, activity);
        assertAuthorized();
        dispatched = true;
        const result = await callback();
        if (activityRow && result?.created_page_id) {
          activityRow.page_id = result.created_page_id;
          this.browserSession.confirmPageCreation(result.created_page_id, activityRow.source);
        }
        outcome = "completed";
        const completed = { ...operation, status: outcome, completed_at: nowIso() };
        await this.finish(completed, serial && visible);
        assertAuthorized();
        return result && typeof result === "object" && !Array.isArray(result)
          ? { ...result, operation: completed, operation_revision: operation.operation_revision }
          : { result, operation: completed, operation_revision: operation.operation_revision };
      } catch (error) {
        // 撤权不撤销已经取得的可信操作结果，也不将未派发记成已执行。
        if (outcome !== "completed" && (started || activity)) {
          if (!started) await this.beginActivity(operation, activity);
          await this.finish({
            ...operation, status: "failed", completed_at: nowIso(),
            error: error instanceof Error ? error.message : String(error),
          }, serial && visible, activityFailureStatus(error, dispatched));
        }
        throw error;
      } finally {
        if (started) this.browserSession.endOperation(operation);
      }
    };
    const execution = serial ? this.serialOperationTail.then(execute) : execute();
    if (serial) this.serialOperationTail = execution.then(() => undefined, () => undefined);
    return await this.track(execution, transportGrant);
  }

  async beginActivity(operation, activity) {
    if (!activity || !this.browserSession.persistent) return;
    const { record, manager, id } = this.browserSession;
    const row = { operation_id: operation.operation_id, action: activity.action, source: activity.source,
      page_id: activity.pageId ?? null, runtime_generation: activity.generation ?? null,
      occurred_at: operation.started_at ?? operation.queued_at, status: "running" };
    // 记录与操作序号必须一起落盘；在派发后崩溃也不能让重启后的操作复用身份。
    record.operation_revision = Math.max(record.operation_revision || 0, operation.operation_revision);
    record.recent_activity = [...record.recent_activity.slice(-199), row];
    await manager.persist();
    manager.notifyWorkspaceChange(id);
    return row;
  }

  async track(execution, transportGrant = undefined) {
    this.acceptedOperationExecutions.set(execution, transportGrant);
    try {
      return await execution;
    } finally {
      this.acceptedOperationExecutions.delete(execution);
    }
  }

  // false只表示本次等待超时；原执行仍在追踪表中，由原执行链结束。
  async drain(timeoutMs = DEFAULT_OPERATION_DRAIN_TIMEOUT_MS, revokedConnectionsOnly = false) {
    return await drainBrowserExecutions(() => {
      if (!revokedConnectionsOnly) return [...this.acceptedOperationExecutions.keys()];
      const revision = this.browserSession.transportOwnerRevision;
      return [...this.acceptedOperationExecutions].flatMap(([execution, grant]) =>
        grant && grant.transportOwnerRevision !== revision ? [execution] : []);
    }, timeoutMs);
  }

  assertTransportOwnerRevision(transportOwnerRevision) {
    if (transportOwnerRevision !== this.browserSession.transportOwnerRevision) {
      const error = new Error("Browser 操作授权版本已撤销");
      error.code = "browser_transport_revoked";
      throw error;
    }
  }

  createOperation({ actor, action, visible = true, interactive = false }) {
    const operationRevision = this.operationRevision + 1;
    this.operationRevision = operationRevision;
    return {
      operation_id: `op_${this.browserSession.id}_${operationRevision}`,
      operation_revision: operationRevision,
      actor,
      action,
      visible,
      interactive,
      queued_at: nowIso(),
      started_at: null,
    };
  }

  async finish(operation, visible, activityStatus = operation.status) {
    const activity = this.browserSession.persistent
      && this.browserSession.record.recent_activity.find(item => item.operation_id === operation.operation_id);
    if (activity) {
      activity.status = activityStatus;
      activity.completed_at = operation.completed_at;
    }
    this.browserSession.record.operation_revision = Math.max(
      Number(this.browserSession.record.operation_revision || 0),
      operation.operation_revision,
    );
    if (operation.operation_revision >= Number(this.browserSession.record.last_operation?.operation_revision || 0)) {
      this.browserSession.record.last_operation = this.browserSession.persistent
        ? { ...operation, error: undefined } : operation;
    }
    if (visible && this.browserSession.record.active_operation?.operation_id === operation.operation_id) {
      this.browserSession.record.active_operation = null;
    }
    this.browserSession.record.updated_at = operation.completed_at;
    if (visible || activity) await this.browserSession.manager.persist();
    if (activity) this.browserSession.manager.notifyWorkspaceChange(this.browserSession.id);
    if (visible) this.browserSession.emit("state", this.browserSession.snapshot());
  }
}

function activityFailureStatus(error, dispatched) {
  // 工具等待超时不能证明已派发动作没有副作用。
  if (error instanceof BrowserToolTimeoutError) return "unknown";
  if (error.code === "browser_transport_revoked") return dispatched ? "unknown" : "cancelled";
  return "failed";
}
