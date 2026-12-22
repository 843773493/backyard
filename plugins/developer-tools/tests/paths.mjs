import { randomUUID } from "node:crypto";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

export function testWorkspace(testUrl) {
  const file = path.relative(import.meta.dirname, fileURLToPath(testUrl)).replace(/\.test\.js$/, "");
  const root = process.env.BACKYARD_PACKAGE_TEST_ROOT ?? path.join(os.tmpdir(), "backyard-developer-tools");
  return path.join(root, file, "workspace", randomUUID());
}
