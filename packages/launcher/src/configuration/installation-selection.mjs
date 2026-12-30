import { mkdir, rename, rm, writeFile } from "node:fs/promises";
import { randomUUID } from "node:crypto";
import path from "node:path";

export function writeInstallationRecord(file, state) {
  return writeInstallationFile(file, JSON.stringify(state));
}

export async function writeInstallationFile(file, content) {
  await mkdir(path.dirname(file), { recursive: true, mode: 0o700 });
  const stage = file + "." + randomUUID();
  try {
    await writeFile(stage, content, { mode: 0o600, flag: "wx", flush: true });
    await rename(stage, file);
  } finally {
    await rm(stage, { force: true });
  }
}

export function selectInstallation(state, target, { rollback = false, operation } = {}) {
  if (rollback && (!state.previous || state.previous.manifest_sha256 !== target.manifest_sha256)) {
    throw new Error("回退目标与上一版不符");
  }
  const same = state.current?.manifest_sha256 === target.manifest_sha256;
  return {
    ...state, current: target, pending: null, committed_operation: operation,
    previous: rollback ? null : (same ? state.previous : state.current) ?? null,
    skipped_digest: rollback ? state.current.manifest_sha256 : same ? state.skipped_digest ?? null : null,
  };
}

export function rejectInstallation(state, target) {
  return { ...state, skipped_digest: target.manifest_sha256, pending: null };
}

export function automaticCandidateAllowed(state, target) {
  return state.skipped_digest !== target.manifest_sha256;
}
