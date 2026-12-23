import type { RuntimeManifest } from './configuration/runtime-manifest.mjs';
export function verifyRollback(runtime: RuntimeManifest, environment: NodeJS.ProcessEnv): Promise<void>;
