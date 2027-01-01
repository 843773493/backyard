import { createHash } from "node:crypto";
import { expect, test } from "bun:test";
import {
  assertNetworkCurrent, networkRevision, validateBrowserNetwork,
} from "../../src/browser/server/resources/browserNetwork.js";
import { validateBrowserCheckpoint } from "../../src/browser/server/resources/browserCheckpoint.js";

const server = "http://proxy.invalid:8080";
const revision = createHash("sha256").update(JSON.stringify([1, "office", "explicit", server, []])).digest("hex");
const binding = { version: 1, profile: "office", mode: "explicit", server, bypass: [], revision };

test("绑定损坏、认证 URL 及额外字段在页面打开前拒绝", () => {
  validateBrowserNetwork(binding);
  for (const change of [{ profile: "native" }, { version: 2 }, { server: "http://other.invalid" },
    { bypass: ["*"] }, { server: "http://private:password@proxy.invalid" }, { auth: {} }]) {
    expect(() => validateBrowserNetwork({ ...binding, ...change })).toThrow();
  }
  const checkpoint = { version: 2, browser_id: "browser", pages: [{}], network_revision: revision };
  validateBrowserCheckpoint("browser", checkpoint, binding);
  expect(() => validateBrowserCheckpoint("browser", checkpoint, undefined)).toThrow();
  expect(() => validateBrowserCheckpoint("browser", { ...checkpoint, version: 1 }, binding)).toThrow();
  expect(() => validateBrowserCheckpoint("browser", { ...checkpoint, network_revision: "other" }, binding)).toThrow();
});

test("冷恢复的核验只对同一请求生效", async () => {
  await Promise.all([revision, "other"].map(value => networkRevision.run(value, async () => {
    await Promise.resolve();
    if (value === revision) assertNetworkCurrent(binding);
    else expect(() => assertNetworkCurrent(binding)).toThrow(/出口已变更/);
  })));
  expect(() => assertNetworkCurrent(binding)).toThrow(/出口已变更/);
  assertNetworkCurrent(undefined);
});
