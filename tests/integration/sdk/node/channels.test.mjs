import assert from "node:assert/strict";
import http from "node:http";
import net from "node:net";
import { once } from "node:events";
import { test } from "node:test";

import { PluginChannelError, createPluginChannels } from "@backyard/plugin-sdk/channels";
import { createJsonRequestReader } from "@backyard/plugin-sdk/http";
import { createPluginRuntimeManagement } from "@backyard/plugin-sdk/runtime";

async function reservePort() {
  const reservation = net.createServer();
  await new Promise((resolve, reject) => {
    reservation.once("error", reject);
    reservation.listen(0, "127.0.0.1", resolve);
  });
  const port = reservation.address().port;
  await new Promise((resolve, reject) => reservation.close(error => error ? reject(error) : resolve()));
  return port;
}

async function readLine(reader, pending = "") {
  while (true) {
    const newline = pending.indexOf("\n");
    if (newline >= 0) {
      return { value: JSON.parse(pending.slice(0, newline)), pending: pending.slice(newline + 1) };
    }
    const next = await reader.read();
    if (next.done) return { value: undefined, pending, done: true };
    pending += Buffer.from(next.value).toString("utf8");
  }
}

const credentialFields = [
  { key: "app_id", label: "App ID", required: true, secret: false },
  { key: "app_secret", label: "App Secret", required: true, secret: true },
];

test("通道启动只消费运行描述，未知可选字段不影响注册", () => {
  const previous = process.env.BACKYARD_PLUGIN_CHANNELS;
  const declaration = {id: "fixture.mock", service_id: "channels", contract_version: 1,
    registration_methods: ["credentials"], credential_fields: credentialFields, capabilities: ["direct_text"]};
  const identity = {instance_scope: "gateway", workspace_id: null, instance_id: "instance-test",
    package_id: "proof.channel-sdk", package_version: "1.0.0", plugin_id: "fixture",
    services: [{service_id: "channels", service_type: "channel", protocol: "http"}]};
  const handlers = {"fixture.mock": {textLimits: {max_segment_characters: 128},
    registrationFlow: async () => ({}), reconcileAccounts: async () => [], send: async () => "sent"}};
  try {
    process.env.BACKYARD_PLUGIN_CHANNELS = JSON.stringify([{...declaration, future_optional: {icon: "channel"}}]);
    const channels = createPluginChannels(identity, handlers, {}, {error() {}});
    const registration = channels.registrations.providers[0];
    assert.equal(registration.provider_id, declaration.id);
    assert.equal(registration.service_id, declaration.service_id);
    assert.equal("future_optional" in registration, false);
    for (const declarations of [[{...declaration, contract_version: 2}], [declaration, declaration],
      [{...declaration, service_id: "missing"}], [{...declaration, contract_version: "bad"}]]) {
      process.env.BACKYARD_PLUGIN_CHANNELS = JSON.stringify(declarations);
      assert.throws(() => createPluginChannels(identity, handlers, {}, {error() {}}));
    }
  } finally {
    if (previous === undefined) delete process.env.BACKYARD_PLUGIN_CHANNELS;
    else process.env.BACKYARD_PLUGIN_CHANNELS = previous;
  }
});

test("channels HTTP 合同覆盖观察接管、发送结果、脱敏与 shutdown 结算", async t => {
  const port = await reservePort();
  const token = "channel-sdk-token";
  const secret = "channel-sdk-registration-secret";
  process.env.BACKYARD_PLUGIN_PORT = String(port);
  process.env.BACKYARD_RUNTIME_CONTROL_TOKEN = token;
  process.env.BACKYARD_PLUGIN_INSTANCE = JSON.stringify({
    gateway_id: "gateway-sdk-test",
    package_id: "proof.channel-sdk",
    plugin_id: "fixture",
    package_version: "1.0.0",
    workspace_id: null,
    instance_scope: "gateway",
    instance_id: "channel-sdk-instance",
    management_protocol_version: 1,
    extension_contract_version: 1,
    services: [{ service_id: "channels", service_type: "channel", protocol: "http" }],
  });
  process.env.BACKYARD_PLUGIN_CHANNELS = JSON.stringify([{
    id: "fixture.mock",
    name: "Fixture",
    service_id: "channels",
    contract_version: 1,
    registration_methods: ["credentials"],
    credential_fields: credentialFields,
    capabilities: ["direct_text"],
    future_optional: {icon: "channel"},
  }]);
  process.env.BACKYARD_PLUGIN_PARAMETERS = "{}";
  process.env.BACKYARD_RUNTIME_OBSERVATION = JSON.stringify({
    instance_id: "channel-sdk-instance",
    revision: "test",
    telemetry: { enabled: false, sample_ratio: 0, sample_buffer_limit: 64 },
    statistics: { enabled: false, collection_interval_ms: 5000 },
  });

  const logs = [];
  const logger = { error: (...values) => logs.push(values) };
  const readJson = createJsonRequestReader(logger);
  let providerContext;
  let releaseHeld;
  let heldSignal;
  let heldAborted = false;
  let shutdownCalled = false;
  const held = new Promise(resolve => { releaseHeld = resolve; });
  const handler = {
    textLimits: { max_segment_characters: 128 },
    async registrationFlow(request) {
      throw new Error(`平台注册失败: ${request.credentials.app_secret}`);
    },
    async reconcileAccounts(_request, context) {
      providerContext = context;
      return [];
    },
    async send(request, context) {
      assert.equal(request.segment.segment_index, 0);
      if (request.segment.text === "failed") {
        throw new PluginChannelError("platform_rejected", "平台明确拒绝", false,
          { deliveryOutcome: "failed" });
      }
      if (request.segment.text === "unknown") throw new Error("平台响应丢失");
      if (request.segment.text === "held") {
        heldSignal = context.signal;
        context.signal.addEventListener("abort", () => { heldAborted = true; }, { once: true });
        await held;
      }
      return `platform-${request.segment.delivery_id}`;
    },
  };

  let server;
  const management = createPluginRuntimeManagement({
    service: "channels",
    logger,
    readJson,
    channels: { "fixture.mock": handler },
    shutdown: async () => {
      shutdownCalled = true;
      await new Promise((resolve, reject) => server.close(error => error ? reject(error) : resolve()));
    },
  });
  server = http.createServer(async (request, response) => {
    try {
      const pathname = new URL(request.url ?? "/", "http://127.0.0.1").pathname;
      if (await management.handleRequest(request, response, pathname)) return;
      response.writeHead(404).end();
    } catch (error) {
      const body = JSON.stringify({ error: error.message });
      response.writeHead(error.statusCode ?? 500, {
        "content-type": "application/json",
        "content-length": Buffer.byteLength(body),
      });
      response.end(body);
    }
  });
  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(port, "127.0.0.1", resolve);
  });
  t.after(async () => {
    if (!server.listening) return;
    server.closeAllConnections();
    await new Promise(resolve => server.close(() => resolve()));
  });
  const endpoint = `http://127.0.0.1:${port}`;
  const headers = { "x-local-token": token };
  const post = (path, body, requestId) => fetch(endpoint + path, {
    method: "POST",
    headers: { ...headers, "content-type": "application/json", "x-request-id": requestId },
    body: JSON.stringify(body),
  });

  const registrations = await (await fetch(endpoint + "/internal/plugin/channels", { headers })).json();
  const [registration] = registrations.providers;
  const target = {
    gateway_id: management.identity.gateway_id,
    package_id: management.identity.package_id,
    package_version: management.identity.package_version,
    plugin_id: management.identity.plugin_id,
    instance_id: management.identity.instance_id,
    provider_id: registration.provider_id,
    service_id: registration.service_id,
    registration_id: registration.registration_id,
  };

  const firstStream = await fetch(endpoint + "/internal/plugin/channels/events", { headers });
  const firstReader = firstStream.body.getReader();
  const reconciled = await post("/internal/plugin/channels/accounts/reconcile", {
    target, configuration_revision: "revision-1", accounts: [],
  }, "reconcile-request");
  const reconciledBody = await reconciled.text();
  assert.equal(reconciled.status, 200, reconciledBody);
  await providerContext.emit({
    event_id: "before-handoff",
    occurred_at: new Date().toISOString(),
    kind: "account_status",
    account_id: "account-1",
    account_status: { account_id: "account-1", connection_state: "connected" },
  });
  const firstEvent = await readLine(firstReader);
  assert.equal(firstEvent.value.event_id, "before-handoff");
  assert.equal(firstEvent.value.sequence, "1");

  const secondStream = await fetch(endpoint + "/internal/plugin/channels/events", { headers });
  const secondReader = secondStream.body.getReader();
  assert.equal((await firstReader.read()).done, true);
  await providerContext.emit({
    event_id: "after-handoff",
    occurred_at: new Date().toISOString(),
    kind: "account_status",
    account_id: "account-1",
    account_status: { account_id: "account-1", connection_state: "connected" },
  });
  const secondEvent = await readLine(secondReader);
  assert.equal(secondEvent.value.event_id, "after-handoff");
  assert.equal(secondEvent.value.sequence, "1");
  assert.notEqual(secondEvent.value.stream_id, firstEvent.value.stream_id);

  const registrationFailure = await post("/internal/plugin/channels/registration-flows", {
    target,
    action: "begin",
    flow_id: "secret-flow",
    registration_method: "credentials",
    credentials: { app_id: "app", app_secret: secret },
  }, "registration-request");
  assert.equal(registrationFailure.status, 502);
  assert.equal((await registrationFailure.text()).includes(secret), false);
  assert.equal(JSON.stringify(logs).includes(secret), false);

  const sendBody = text => ({
    target,
    account_id: "account-1",
    conversation: { conversation_kind: "direct", conversation_id: "chat-1", display_name: "Chat" },
    source_message_id: "source-1",
    segment: { delivery_id: `delivery-${text}`, segment_index: 0, text },

  });
  const failed = await post("/internal/plugin/channels/send", sendBody("failed"), "send-failed");
  const failedEvents = (await failed.text()).trim().split("\n").map(JSON.parse);
  assert.deepEqual(failedEvents.map(event => event.kind), ["started", "failed"]);
  assert.equal(failedEvents[1].failure.code, "platform_rejected");
  const unknown = await post("/internal/plugin/channels/send", sendBody("unknown"), "send-unknown");
  const unknownEvents = (await unknown.text()).trim().split("\n").map(JSON.parse);
  assert.deepEqual(unknownEvents.map(event => event.kind), ["started"]);

  const heldResponse = await post("/internal/plugin/channels/send", sendBody("held"), "send-held");
  const heldReader = heldResponse.body.getReader();
  const heldStarted = await readLine(heldReader);
  assert.equal(heldStarted.value.kind, "started");
  const closed = once(server, "close");
  const shutdown = await fetch(endpoint + "/internal/plugin/shutdown", { method: "POST", headers });
  assert.equal(shutdown.status, 200);
  for (let index = 0; index < 100 && !heldAborted; index += 1) {
    await new Promise(resolve => setTimeout(resolve, 5));
  }
  assert.equal(heldSignal.aborted, true);
  assert.equal(heldAborted, true);
  assert.equal(shutdownCalled, false);
  releaseHeld();
  // 平台已取得成功回执，先前的停止信号不能抹掉该事实。
  const heldSent = await readLine(heldReader, heldStarted.pending);
  assert.equal(heldSent.value.kind, "sent");
  assert.equal(heldSent.value.platform_message_id, "platform-delivery-held");
  assert.equal((await heldReader.read()).done, true);
  await closed;
  assert.equal(shutdownCalled, true);
  assert.equal((await secondReader.read()).done, true);
});
