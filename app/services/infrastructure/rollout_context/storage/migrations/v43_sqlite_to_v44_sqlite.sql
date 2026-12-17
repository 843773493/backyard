ALTER TABLE context_assemblies ADD COLUMN replay_retired_at TEXT;

CREATE INDEX context_assemblies_replay_expiry
ON context_assemblies(session_id, thread_id, terminal_at)
WHERE replay_retired_at IS NULL AND status='terminal' AND turn_id IS NOT NULL;
