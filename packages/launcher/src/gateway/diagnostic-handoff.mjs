import { randomUUID } from "node:crypto";
import { mkdir, readFile, rename, rm, stat, writeFile } from "node:fs/promises";
import path from "node:path";

const RETENTION_MS = 90 * 86_400_000;
const MAX_EVENTS = 10_000;
const MAX_BYTES = 4 * 1024 * 1024;

export async function recordGatewayIncident(home, gatewayId, event, { identityRoot } = {}) {
  const directory = path.join(home, "state", "gateway");
  if (!gatewayId) {
    // 尚未通过健康检查的候选沿用原 Gateway 身份文件。
    gatewayId = JSON.parse(await readFile(path.join(identityRoot ?? directory, "identity.json"), "utf8")).gateway_id;
  }
  if (!/^gateway_[0-9a-f]{32}$/.test(gatewayId)) throw new Error("Gateway 异常交接缺少有效身份");

  const file = path.join(directory, "diagnostic-handoff.json");
  let events = [];
  try {
    if ((await stat(file)).size > MAX_BYTES) throw new Error("Gateway 异常交接文件超过上限");
    const receipt = JSON.parse(await readFile(file, "utf8"));
    if (receipt.version !== 1 || receipt.gateway_id !== gatewayId || !Array.isArray(receipt.events)) {
      throw new Error("Gateway 异常交接版本或身份不匹配");
    }
    events = receipt.events;
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }
  if (events.some(previous => previous.instance_id === event.instance_id)) return;
  const cutoff = event.at_ms - RETENTION_MS;
  events = [...events, event].filter(previous => previous.at_ms > cutoff)
    .sort((left, right) => left.at_ms - right.at_ms).slice(-MAX_EVENTS);
  await mkdir(directory, { recursive: true, mode: 0o700 });
  const temporary = `${file}.${randomUUID()}.tmp`;
  try {
    await writeFile(temporary, JSON.stringify({ version: 1, gateway_id: gatewayId, events }), {
      mode: 0o600, flag: "wx", flush: true,
    });
    await rename(temporary, file);
  } finally {
    await rm(temporary, { force: true });
  }
}
