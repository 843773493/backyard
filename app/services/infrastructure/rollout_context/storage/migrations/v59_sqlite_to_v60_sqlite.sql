-- selection 的贡献来源以共享小整数定位。未纳入请求的来源身份也能独立保留。

CREATE TABLE context_assembly_contribution_keys (
    contribution_key INTEGER PRIMARY KEY,
    contribution_id TEXT NOT NULL UNIQUE
);

INSERT INTO context_assembly_contribution_keys(contribution_id)
SELECT DISTINCT contribution_id FROM context_assembly_selection_uses WHERE contribution_id IS NOT NULL;

DROP TRIGGER context_assembly_selections_insert;
DROP TRIGGER context_assembly_selections_release_detail;
DROP VIEW context_assembly_selections;
DROP INDEX context_assembly_selection_uses_description;
DROP INDEX context_assembly_selection_uses_contribution;
ALTER TABLE context_assembly_selection_uses RENAME TO old_assembly_selection_uses;

CREATE TABLE context_assembly_selection_uses (
    assembly_id TEXT NOT NULL,
    plan_ordinal INTEGER NOT NULL,
    description_id INTEGER NOT NULL REFERENCES context_assembly_selection_descriptions(description_id),
    included INTEGER NOT NULL,
    detail_ref TEXT,
    contribution_key INTEGER REFERENCES context_assembly_contribution_keys(contribution_key),
    source_cut_position_kind TEXT,
    source_cut_item_id TEXT,
    CHECK (
        (source_cut_position_kind IS NULL AND source_cut_item_id IS NULL)
        OR (source_cut_position_kind IS 'start' AND source_cut_item_id IS NULL AND included=1)
        OR (source_cut_position_kind IS 'after_canonical' AND source_cut_item_id IS NOT NULL
            AND length(source_cut_item_id)>0 AND included=1)
    ),
    PRIMARY KEY(assembly_id,plan_ordinal)
) WITHOUT ROWID;
CREATE INDEX context_assembly_selection_uses_description ON context_assembly_selection_uses(description_id,assembly_id);
CREATE UNIQUE INDEX context_assembly_selection_uses_contribution
    ON context_assembly_selection_uses(contribution_key,assembly_id) WHERE contribution_key IS NOT NULL;

INSERT INTO context_assembly_selection_uses(
    assembly_id,plan_ordinal,description_id,included,detail_ref,contribution_key,
    source_cut_position_kind,source_cut_item_id
)
SELECT old.assembly_id,old.plan_ordinal,old.description_id,old.included,old.detail_ref,k.contribution_key,
       old.source_cut_position_kind,old.source_cut_item_id
FROM old_assembly_selection_uses old
LEFT JOIN context_assembly_contribution_keys k ON k.contribution_id=old.contribution_id;

DROP TABLE old_assembly_selection_uses;

CREATE VIEW context_assembly_selections AS
SELECT u.assembly_id, u.plan_ordinal, d.ref_type, d.ref_id, d.ref_thread_id, u.included, d.source_revision, d.content_length, d.content_hash, d.visibility, d.protection, d.availability, d.base_delta_role, u.detail_ref, k.contribution_id, u.source_cut_position_kind, u.source_cut_item_id, d.ref_item_sequence
FROM context_assembly_selection_uses u JOIN context_assembly_selection_descriptions d USING(description_id)
LEFT JOIN context_assembly_contribution_keys k USING(contribution_key);

CREATE TRIGGER context_assembly_selections_insert INSTEAD OF INSERT ON context_assembly_selections BEGIN
    SELECT RAISE(ABORT,'duplicate assembly selection identity') WHERE EXISTS (
        SELECT 1 FROM context_assembly_selection_descriptions d
        CROSS JOIN context_assembly_selection_uses u USING(description_id)
        WHERE d.ref_type=NEW.ref_type AND d.ref_id=NEW.ref_id AND d.ref_thread_id=NEW.ref_thread_id
            AND u.assembly_id=NEW.assembly_id
    );
    SELECT RAISE(ABORT,'invalid assembly selection source cut')
    WHERE NEW.source_cut_position_kind IS NOT NULL AND NEW.ref_type<>'request_only';
    INSERT INTO context_assembly_selection_descriptions(ref_type, ref_id, ref_thread_id, source_revision, content_length, content_hash, visibility, protection, availability, base_delta_role, ref_item_sequence)
    SELECT NEW.ref_type, NEW.ref_id, NEW.ref_thread_id, NEW.source_revision, NEW.content_length, NEW.content_hash, NEW.visibility, NEW.protection, NEW.availability, NEW.base_delta_role, NEW.ref_item_sequence
    WHERE NOT EXISTS (SELECT 1 FROM context_assembly_selection_descriptions d WHERE (d.ref_type, d.ref_id, d.ref_thread_id, d.source_revision, d.content_length, d.content_hash, d.visibility, d.protection, d.availability, d.base_delta_role, d.ref_item_sequence) IS (NEW.ref_type, NEW.ref_id, NEW.ref_thread_id, NEW.source_revision, NEW.content_length, NEW.content_hash, NEW.visibility, NEW.protection, NEW.availability, NEW.base_delta_role, NEW.ref_item_sequence));
    INSERT INTO context_assembly_contribution_keys(contribution_id)
    SELECT NEW.contribution_id WHERE NEW.contribution_id IS NOT NULL
    ON CONFLICT(contribution_id) DO NOTHING;
    INSERT INTO context_assembly_selection_uses(assembly_id, plan_ordinal, included, detail_ref, contribution_key, source_cut_position_kind, source_cut_item_id, description_id)
    VALUES (NEW.assembly_id, NEW.plan_ordinal, NEW.included, NEW.detail_ref,
            (SELECT contribution_key FROM context_assembly_contribution_keys WHERE contribution_id=NEW.contribution_id),
            NEW.source_cut_position_kind, NEW.source_cut_item_id, (SELECT d.description_id FROM context_assembly_selection_descriptions d WHERE (d.ref_type, d.ref_id, d.ref_thread_id, d.source_revision, d.content_length, d.content_hash, d.visibility, d.protection, d.availability, d.base_delta_role, d.ref_item_sequence) IS (NEW.ref_type, NEW.ref_id, NEW.ref_thread_id, NEW.source_revision, NEW.content_length, NEW.content_hash, NEW.visibility, NEW.protection, NEW.availability, NEW.base_delta_role, NEW.ref_item_sequence)));
END;

CREATE TRIGGER context_assembly_selections_release_detail INSTEAD OF UPDATE OF detail_ref ON context_assembly_selections
BEGIN
    SELECT RAISE(ABORT,'assembly selection detail can only be released') WHERE NEW.detail_ref IS NOT NULL;
    UPDATE context_assembly_selection_uses SET detail_ref=NULL
    WHERE assembly_id=OLD.assembly_id AND plan_ordinal=OLD.plan_ordinal;
END;
