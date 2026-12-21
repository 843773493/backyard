import { createHash, randomUUID } from "node:crypto";

import { failureMessage } from "@backyard/plugin-sdk/failures";

import { RegistrationFlows } from "./flows.mjs";
import {
  accountStatus,
  credentials,
  failure,
  providerError,
  requireValue,
  sdkLogger,
} from "./shared.mjs";

function accountSecrets(account, proxyUrl) {
  const value = credentials(account.credentials);
  return [value.appId, value.appSecret, proxyUrl].filter(Boolean);
}

function fingerprint(account, proxyUrl) {
  return createHash("sha256").update(JSON.stringify({
    provider_id: account.provider_id,
    platform_identity: account.platform_identity,
    tenant_id: account.tenant_id,
    registration_method: account.registration_method,
    parameters: account.parameters,
    credentials: account.credentials,
    proxy_url: proxyUrl,
  })).digest("hex");
}

export class ChannelProviderOwner {
  constructor({
    providerId,
    textLimits,
    runtimeLogger,
    verifyCredentials,
    createQr,
    Connection,
    platformSdk,
  }) {
    this.providerId = providerId;
    this.textLimits = textLimits;
    this.runtimeLogger = runtimeLogger;
    this.Connection = Connection;
    this.platformSdk = platformSdk;
    this.records = new Map();
    this.context = null;
    this.reconcileTail = Promise.resolve();
    this.closing = false;
    this.flows = new RegistrationFlows({
      providerId,
      verifyCredentials: options => verifyCredentials({ ...options, runtimeLogger, sdk: platformSdk }),
      createQr: options => createQr({ ...options, runtimeLogger, sdk: platformSdk }),
    });
    this.handler = Object.freeze({
      textLimits,
      registrationFlow: (request, context) => this.registrationFlow(request, context),
      reconcileAccounts: (request, context) => this.reconcileAccounts(request, context),
      send: (request, context) => this.send(request, context),
    });
  }

  registrationFlow(request, context) {
    requireValue(!this.closing, "provider_stopping", "通道 provider 正在停止");
    return this.flows.call(request, context);
  }

  reconcileAccounts(request, context) {
    requireValue(!this.closing, "provider_stopping", "通道 provider 正在停止");
    const run = this.reconcileTail.then(() => this.reconcile(request, context));
    this.reconcileTail = run.catch(() => undefined);
    return run;
  }

  async reconcile(request, context) {
    this.context = context;
    const proxyUrl = request.network_proxy?.proxy_url;
    const desired = new Map(request.accounts.map(account => [account.account_id, account]));
    const blocked = new Set();
    const stops = [];
    for (const [accountId, record] of this.records) {
      const account = desired.get(accountId);
      const changed = account?.connect_enabled && fingerprint(account, proxyUrl) !== record.fingerprint;
      const retry = account?.connect_enabled && record.state === "failed"
        && record.configurationRevision !== request.configuration_revision;
      if (!account?.connect_enabled || changed || retry) {
        stops.push(this.stopRecord(record).then(() => {
          this.records.delete(accountId);
        }, error => {
          blocked.add(accountId);
          record.state = "failed";
          record.error = providerError(error, {
            secrets: record.secrets,
            code: "account_stop_failed",
          });
        }));
      }
    }
    await Promise.all(stops);

    await Promise.all(request.accounts.map(async account => {
      if (!account.connect_enabled || blocked.has(account.account_id)) return;
      const current = this.records.get(account.account_id);
      if (current) {
        current.configurationRevision = request.configuration_revision;
        return;
      }
      await this.startRecord(account, proxyUrl, request.configuration_revision, context.signal);
    }));

    return request.accounts.map(account => {
      const record = this.records.get(account.account_id);
      if (record) return accountStatus(account.account_id, record.state, record.error, record.secrets);
      if (!account.connect_enabled) return accountStatus(account.account_id, "stopped");
      return accountStatus(account.account_id, "failed",
        failure("account_start_failed", "账号连接未建立"));
    });
  }

  async startRecord(account, proxyUrl, configurationRevision, signal) {
    const record = {
      account,
      proxyUrl,
      fingerprint: fingerprint(account, proxyUrl),
      configurationRevision,
      connection: null,
      state: "connecting",
      error: null,
      secrets: accountSecrets(account, proxyUrl),
    };
    this.records.set(account.account_id, record);
    await this.publishStatus(record).catch(error => this.log(record, "账号连接状态发布失败", error));
    const connection = new this.Connection({
      account,
      proxyUrl,
      runtimeLogger: this.runtimeLogger.withContext({
        provider_id: this.providerId,
        account_id: account.account_id,
      }),
      emit: event => this.emit(record, event),
      sdk: this.platformSdk,
    });
    record.connection = connection;
    try {
      await connection.start(signal);
      if (this.records.get(account.account_id) !== record || this.closing) {
        await connection.close();
        return;
      }
      record.state = "connected";
      record.error = null;
      await this.publishStatus(record).catch(error => this.log(record, "账号连接状态发布失败", error));
    } catch (error) {
      record.error = providerError(error, {
        secrets: record.secrets,
        code: "account_connection_failed",
        retryable: true,
      });
      record.state = "failed";
      try {
        await connection.close();
        record.connection = null;
      } catch (closeError) {
        record.error = providerError(closeError, {
          secrets: record.secrets,
          code: "account_stop_failed",
        });
        this.log(record, "失败账号连接清理失败", closeError);
      }
      await this.publishStatus(record).catch(statusError => this.log(record, "账号失败状态发布失败", statusError));
    }
  }

  async stopRecord(record) {
    record.state = "stopping";
    record.error = null;
    await this.publishStatus(record).catch(error => this.log(record, "账号停止状态发布失败", error));
    await record.connection?.close();
    record.connection = null;
    record.state = "stopped";
    await this.publishStatus(record).catch(error => this.log(record, "账号已停止状态发布失败", error));
  }

  async emit(record, event) {
    requireValue(!this.closing && this.records.get(record.account.account_id) === record,
      "stale_account_connection", "账号连接已经失效");
    if (event.kind === "account_status") {
      record.state = event.account_status?.connection_state ?? record.state;
      record.error = event.account_status?.failure
        ? failure(event.account_status.failure.code,
          failureMessage(event.account_status.failure.message, { secrets: record.secrets }),
          event.account_status.failure.retryable)
        : null;
    } else {
      requireValue(record.state === "connected", "account_not_connected", "账号未连接，拒绝接收平台消息");
    }
    requireValue(this.context, "event_stream_unavailable", "通道事件流尚未建立", true);
    await this.context.emit(event);
  }

  publishStatus(record) {
    requireValue(!this.closing && this.records.get(record.account.account_id) === record,
      "stale_account_connection", "账号连接已经失效");
    requireValue(this.context, "event_stream_unavailable", "通道事件流尚未建立", true);
    return this.context.emit({
      event_id: randomUUID(),
      occurred_at: new Date().toISOString(),
      kind: "account_status",
      account_id: record.account.account_id,
      account_status: accountStatus(record.account.account_id, record.state, record.error, record.secrets),
    });
  }

  async send(request, context) {
    const record = this.records.get(request.account_id);
    if (!record || record.state !== "connected" || !record.connection) {
      throw failure("account_not_connected", "账号当前未连接，未向平台发起发送", false, "failed");
    }
    try {
      context.signal.throwIfAborted();
      return await record.connection.send(request, context.signal);
    } catch (error) {
      throw providerError(error, {
        secrets: record.secrets,
        code: "platform_send_unknown",
        retryable: true,
        deliveryOutcome: "unknown",
      });
    }
  }

  log(record, message, error) {
    sdkLogger(this.runtimeLogger, record.secrets).error(message, error);
  }

  async close() {
    if (this.closing) return this.closeTask;
    this.closing = true;
    this.flows.close();
    this.closeTask = (async () => {
      await this.reconcileTail;
      const records = [...this.records.values()];
      const results = await Promise.allSettled(records.map(record => record.connection?.close()));
      this.records.clear();
      const failures = results.filter(result => result.status === "rejected").map(result => result.reason);
      if (failures.length) throw new AggregateError(failures, `${this.providerId} 账号连接未全部退出`);
    })();
    return this.closeTask;
  }
}
