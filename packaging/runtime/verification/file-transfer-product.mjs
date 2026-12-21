import assert from "node:assert/strict";
import { createHash, randomUUID } from "node:crypto";
import { setTimeout as delay } from "node:timers/promises";

export async function verifyFileTransferProduct(requestJson, { gatewayId, workspaceId }) {
  const headers = { "X-Backyard-Workspace-Id": workspaceId, "X-Backyard-Target-Gateway-Id": gatewayId };
  const route = "/api/v1/workspace/files/transfers";
  const operationId = "op_" + randomUUID().replaceAll("-", "");
  const operation = route + "/" + operationId;
  const filename = operationId + ".txt";
  const body = Buffer.from("Backyard 安装版文件传输");
  const hash = createHash("sha512").update(body).digest().subarray(0, 33).toString("base64url");
  const directory = (await requestJson("/api/v1/workspace/files?limit=1", { headers })).data;
  const manifest = {
    client_id: randomUUID(),
    files: [{ path: filename, size: body.length, hashes: [hash] }],
  };
  const post = async (path, body, extraHeaders) =>
    (await requestJson(path, { method: "POST", headers: { ...headers, ...extraHeaders }, body })).data;

  const accepted = await post(route, JSON.stringify({
    ...manifest,
    intent: {
      client_operation_id: operationId,
      client_sequence: 1,
      directory_key: directory.directory_key,
      expected_directory_revision: directory.directory_revision,
    },
  }));
  assert.equal(accepted.state, "receiving");
  const { sender } = await post(operation + "/claim", JSON.stringify(manifest));
  const senderHeaders = { "X-Backyard-Upload-Sender": sender };
  assert.deepEqual((await post(operation + "/parts/0/handshake", undefined, senderHeaders)).missing, [hash]);
  await post(operation + "/parts/0/chunk", body, {
    ...senderHeaders,
    "Content-Type": "application/octet-stream",
    "X-Backyard-Upload-Hash": hash,
  });
  await post(operation + "/complete", undefined, senderHeaders);
  let receipt;
  for (const deadline = performance.now() + 10_000; performance.now() < deadline; ) {
    receipt = (await requestJson(operation, { headers })).data;
    if (!["queued", "running"].includes(receipt.state)) break;
    await delay(50);
  }
  assert.equal(receipt?.state, "committed", JSON.stringify(receipt));
  const published = (await requestJson("/api/v1/workspace/files/content?path=" + filename, { headers })).data;
  assert.equal(published.content, body.toString("utf8"));
  console.log("安装版文件传输已发布，文件正文通过核对");
}
