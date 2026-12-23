import { initializeUserConfiguration } from "./config-bootstrap.mjs";

// 仅在用户请求回退时，由上一版数据 owner 核实实际格式，包括延迟升级的历史。
export async function verifyRollback(runtime, environment) {
  const { output } = await initializeUserConfiguration({
    runtime, environment, args: ["migrate", "--preview", "--rollback-check"],
  });
  const result = JSON.parse(output);
  if (result.read_only !== true || result.rollback_check !== 1 || result.upgrade_required !== false) {
    throw new Error(`无法确认 ${runtime.version} 可直接读取当前数据，保留当前程序：${Object.keys(result.upgrades ?? {}).join("、")}`);
  }
}
