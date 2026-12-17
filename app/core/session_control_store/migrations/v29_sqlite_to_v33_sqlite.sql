DROP TABLE collaboration_team_memberships;
DROP TABLE collaboration_members;
DROP TABLE collaboration_boards;

ALTER TABLE thread_creation_records DROP COLUMN collaboration_precondition_revision;
ALTER TABLE thread_creation_records DROP COLUMN membership_preimage_hash;

DROP INDEX idx_background_mailbox_owner;
ALTER TABLE background_mailbox DROP COLUMN agent_id;
ALTER TABLE background_consumptions DROP COLUMN agent_id;
