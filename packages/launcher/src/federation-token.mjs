import path from "node:path";
import { captureRuntimeCommand } from "./runtime-command.mjs";

export async function issueFederationToken({
  runtime,
  environment,
  args,
  captureCommand = captureRuntimeCommand,
}) {
  const env = {
    ...environment,
    PYTHONPATH: [runtime.applicationRoot, environment.PYTHONPATH].filter(Boolean).join(path.delimiter),
  };
  try {
    const { stdout } = await captureCommand(
      [runtime.pythonExecutable, "-m", "app.gateway.federation_pairing", ...args],
      { cwd: runtime.applicationRoot, env },
    );
    return stdout.trim();
  } catch (error) {
    if (typeof error.code === "number" || error.signal) {
      throw new Error(`签发 Gateway 配对令牌失败: exit=${error.code ?? error.signal}\n${error.stderr.trim()}`);
    }
    throw new Error(
      `签发 Gateway 配对令牌失败: ${runtime.pythonExecutable}: ${error.message}`,
      { cause: error },
    );
  }
}
