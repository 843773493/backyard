interface Version { version: string; manifest_sha256: string }
interface Selection {
  current?: Version | null;
  previous?: Version | null;
  skipped_digest?: string | null;
}

export function writeInstallationRecord(file: string, state: object): Promise<void>;
export function selectInstallation<T extends Selection>(state: T, target: Version,
  options?: { rollback?: boolean; operation?: string }): Omit<T, 'pending' | 'committed_operation' | 'current' | 'previous' | 'skipped_digest'> & {
    current: Version; previous: Version | null; pending: null; committed_operation?: string; skipped_digest: string | null;
  };
export function rejectInstallation<T extends Selection>(state: T, target: Version):
  Omit<T, 'pending' | 'skipped_digest'> & { pending: null; skipped_digest: string };
export function automaticCandidateAllowed(state: Selection, target: Version): boolean;
