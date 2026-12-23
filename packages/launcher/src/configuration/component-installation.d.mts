interface RuntimeRelease {
  target: string;
  version: string;
  manifest_sha256: string;
  public_key: string;
  directory: string;
  channel?: string;
}

export function generationLocation(home: string, release: RuntimeRelease): string;
export function verifyNpmGeneration(home: string, release: RuntimeRelease): Promise<string>;
export function preparedGeneration(home: string, release: RuntimeRelease): Promise<string | null>;
export function enabledNpmRelease(home: string, entry: string, release: RuntimeRelease): Promise<RuntimeRelease | null>;
export function enableNpmRelease(home: string, entry: string, release: RuntimeRelease, selected: RuntimeRelease): Promise<void>;
export function acceptNpmUpdate(options: {
  backyardHome: string; entry: string; release: RuntimeRelease & { channel: string }; current: RuntimeRelease;
  candidate: RuntimeRelease; indexBytes: Buffer; automatic?: boolean;
}): Promise<{ assertCurrent(): Promise<void> } | null>;
export function cleanRuntimeInstallations(home: string, options?: { releasePin?: boolean }): Promise<void>;
export function prepareRuntimeGeneration(options: {
  backyardHome: string; release: RuntimeRelease; pin?: boolean;
  readArchive?: (component: { id: string; archive_sha256: string; archive_bytes: number }) => Promise<string[]>;
  onComponent?: (event: { id: string; transferred: number; total: number; reused: boolean }) => void;
}): Promise<string>;
export function readComponentUpdateSource(home: string): Promise<URL | null>;
export function writeComponentUpdateSource(home: string, value: string | null): Promise<string | null>;
