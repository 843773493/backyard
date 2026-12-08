import { failureMessage } from "@boxteam/plugin-sdk/failures";
import { PluginChannelError } from "@boxteam/plugin-sdk/channels";

import { credentials, registrationIdentity, requireValue } from "./shared.mjs";

const TERMINAL_STATUSES = new Set(["saved", "expired", "rejected", "cancelled", "failed"]);

export class RegistrationFlows {
  constructor({ providerId, createQr, verifyCredentials }) {
    this.providerId = providerId;
    this.createQr = createQr;
    this.verifyCredentials = verifyCredentials;
    this.flows = new Map();
  }

  async call(request, context) {
    const method = request.registration_method;
    if (request.action === "begin") {
      requireValue(!this.flows.has(request.flow_id), "registration_flow_exists", "注册操作已经存在");
      requireValue(["qr", "credentials"].includes(method), "registration_method_invalid", "注册方式无效");
      const flow = method === "credentials"
        ? await this.beginCredentials(request, context)
        : await this.beginQr(request, context);
      const result = { flow: this.publicFlow(flow, context) };
      if (TERMINAL_STATUSES.has(flow.status)) this.release(request.flow_id, flow);
      else {
        this.flows.set(request.flow_id, flow);
        this.scheduleExpiry(flow);
      }
      return result;
    }
    const flow = this.flows.get(request.flow_id);
    requireValue(flow, "registration_flow_not_found", "注册操作不存在或已经结束");
    if (request.action === "poll") {
      try {
        await flow.poll?.(context.signal);
      } catch (error) {
        this.fail(flow, error);
      }
      this.expire(flow);
      const result = { flow: this.publicFlow(flow, context) };
      if (TERMINAL_STATUSES.has(flow.status)) this.release(request.flow_id, flow);
      return result;
    }
    if (request.action === "cancel") {
      flow.status = "cancelled";
      flow.nextAction = "done";
      const result = { flow: this.publicFlow(flow, context) };
      this.release(request.flow_id, flow);
      return result;
    }
    requireValue(request.action === "confirm", "registration_action_invalid", "注册操作 action 无效");
    this.expire(flow);
    if (TERMINAL_STATUSES.has(flow.status)) this.release(request.flow_id, flow);
    requireValue(flow.status === "save_ready" && flow.material,
      "registration_not_ready", "注册操作尚未取得可保存账号");
    flow.status = "saved";
    flow.nextAction = "done";
    const result = { flow: this.publicFlow(flow, context), material: flow.material };
    this.release(request.flow_id, flow);
    return result;
  }

  async beginCredentials(request, context) {
    const value = credentials(request.credentials);
    const expiresAt = Date.now() + 5 * 60_000;
    const flow = {
      id: request.flow_id,
      method: "credentials",
      status: "waiting",
      nextAction: "poll",
      expiresAt,
    };
    try {
      requireValue(typeof this.verifyCredentials === "function",
        "registration_unavailable", "平台未提供凭据验证");
      const verified = await this.verifyCredentials({
        credentials: value,
        proxyUrl: request.network_proxy?.proxy_url,
        signal: context.signal,
      });
      flow.status = "save_ready";
      flow.nextAction = "confirm";
      flow.material = {
        account: verified.account,
        parameters: verified.parameters ?? {},
        credentials: { app_id: value.appId, app_secret: value.appSecret },
      };
    } catch (error) {
      this.fail(flow, error);
    }
    return flow;
  }

  async beginQr(request, context) {
    requireValue(typeof this.createQr === "function", "registration_unavailable", "平台未提供扫码注册");
    const flow = {
      id: request.flow_id,
      method: "qr",
      status: "waiting",
      nextAction: "poll",
      expiresAt: Date.now() + 10 * 60_000,
    };
    try {
      await this.createQr({ flow, proxyUrl: request.network_proxy?.proxy_url, signal: context.signal });
    } catch (error) {
      this.fail(flow, error);
    }
    if (flow.status !== "failed") {
      requireValue(typeof flow.poll === "function" && typeof flow.cancel === "function",
        "registration_unavailable", "平台扫码注册没有返回有效控制器");
    }
    return flow;
  }

  expire(flow) {
    if (flow.status !== "saved" && flow.status !== "cancelled" && flow.expiresAt <= Date.now()) {
      flow.status = "expired";
      flow.nextAction = "done";
      flow.material = undefined;
    }
  }

  fail(flow, error) {
    flow.status = "failed";
    flow.nextAction = "done";
    flow.material = undefined;
    flow.error = {
      code: error instanceof PluginChannelError ? error.code : "registration_failed",
      message: failureMessage(error),
      retryable: error instanceof PluginChannelError && error.retryable,
    };
  }

  scheduleExpiry(flow) {
    flow.expiryTimer = setTimeout(() => {
      if (this.flows.get(flow.id) !== flow) return;
      this.expire(flow);
      this.release(flow.id, flow);
    }, Math.max(0, flow.expiresAt - Date.now()));
    flow.expiryTimer.unref?.();
  }

  publicFlow(flow, context) {
    return {
      flow_id: flow.id,
      provider: registrationIdentity(context),
      registration_method: flow.method,
      status: flow.status,
      next_action: flow.nextAction,
      ...(flow.authorizationUri ? { authorization_uri: flow.authorizationUri } : {}),
      ...(flow.qrCodeData ? { qr_code_data: flow.qrCodeData } : {}),
      ...(flow.nextPollAt ? { next_poll_at: new Date(flow.nextPollAt).toISOString() } : {}),
      ...(flow.expiresAt ? { expires_at: new Date(flow.expiresAt).toISOString() } : {}),
      ...(flow.material?.account ? { candidate: flow.material.account } : {}),
      ...(flow.error ? { failure: {
        code: flow.error.code ?? "registration_failed",
        message: flow.error.message ?? "平台注册失败",
        retryable: !!flow.error.retryable,
      } } : {}),
    };
  }

  release(id, flow) {
    const current = this.flows.get(id);
    if (current && current !== flow) return;
    clearTimeout(flow.expiryTimer);
    flow.cancel?.();
    flow.material = undefined;
    if (current === flow) this.flows.delete(id);
  }

  close() {
    for (const [id, flow] of this.flows) this.release(id, flow);
  }
}
