interface RuntimeResources {
  readonly schemaVersion: number;
  readonly distribution: 'source-development' | 'source-installed' | 'npm' | 'standalone';
  readonly edition: 'stable' | 'insiders';
  readonly version: string;
  readonly pythonExecutable: string;
  readonly applicationRoot: string;
  readonly configResources: Readonly<Record<string, string>>;
  readonly skillResources: string;
  readonly bundledPlugins: readonly ({ package_id: string; package_version: string } & ({ directory: string } | { archive: string }))[];
  readonly webAssets: string | null;
  readonly desktopExecutable: string | null;
  readonly chromiumExecutable: string | null;
  readonly node: { source: 'launcher'; executable: null } | { source: 'bundled'; executable: string };
}
export interface RuntimeManifest extends RuntimeResources {
  readonly manifestPath: string;
  readonly runtimeRoot: string;
}
export function validateRuntimeManifest(value: unknown): RuntimeResources;
export function resolveRuntimeManifest(manifestPath: string, value: unknown): RuntimeManifest;
export function loadRuntimeManifest(manifestPath: string): RuntimeManifest;
export function assertRuntimeResources(manifest: RuntimeManifest): void;
export function resolveNodeExecutable(manifest: RuntimeManifest): string;
