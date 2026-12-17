-- 封存共享不可变说明，按 request 保留原选择与来源顺序。

ALTER TABLE context_assembly_selections RENAME TO old_assembly_selections;

CREATE TABLE context_assembly_selection_descriptions (
    description_id INTEGER PRIMARY KEY,
    ref_type TEXT NOT NULL,
    ref_id TEXT NOT NULL,
    ref_thread_id TEXT NOT NULL CHECK(length(ref_thread_id)>0),
    source_revision TEXT,
    content_length INTEGER,
    content_hash TEXT,
    visibility TEXT NOT NULL,
    protection TEXT NOT NULL,
    availability TEXT NOT NULL,
    base_delta_role TEXT NOT NULL,
    ref_item_sequence INTEGER
);
CREATE TABLE context_assembly_selection_uses (
    assembly_id TEXT NOT NULL,
    plan_ordinal INTEGER NOT NULL,
    description_id INTEGER NOT NULL REFERENCES context_assembly_selection_descriptions(description_id),
    included INTEGER NOT NULL,
    detail_ref TEXT,
    contribution_id TEXT,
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
CREATE INDEX context_assembly_selection_descriptions_ref ON context_assembly_selection_descriptions(ref_type,ref_id,ref_thread_id);
CREATE UNIQUE INDEX context_assembly_selection_uses_contribution
    ON context_assembly_selection_uses(assembly_id,contribution_id) WHERE contribution_id IS NOT NULL;

INSERT INTO context_assembly_selection_descriptions(ref_type, ref_id, ref_thread_id, source_revision, content_length, content_hash, visibility, protection, availability, base_delta_role, ref_item_sequence)
SELECT DISTINCT ref_type, ref_id, ref_thread_id, source_revision, content_length, content_hash, visibility, protection, availability, base_delta_role, ref_item_sequence FROM old_assembly_selections;
INSERT INTO context_assembly_selection_uses(assembly_id, plan_ordinal, included, detail_ref, contribution_id, source_cut_position_kind, source_cut_item_id, description_id)
SELECT o.assembly_id, o.plan_ordinal, o.included, o.detail_ref, o.contribution_id, o.source_cut_position_kind, o.source_cut_item_id,d.description_id FROM old_assembly_selections o
LEFT JOIN context_assembly_selection_descriptions d ON (d.ref_type, d.ref_id, d.ref_thread_id, d.source_revision, d.content_length, d.content_hash, d.visibility, d.protection, d.availability, d.base_delta_role, d.ref_item_sequence) IS (o.ref_type, o.ref_id, o.ref_thread_id, o.source_revision, o.content_length, o.content_hash, o.visibility, o.protection, o.availability, o.base_delta_role, o.ref_item_sequence);
DROP TABLE old_assembly_selections;

CREATE VIEW context_assembly_selections AS
SELECT u.assembly_id, u.plan_ordinal, d.ref_type, d.ref_id, d.ref_thread_id, u.included, d.source_revision, d.content_length, d.content_hash, d.visibility, d.protection, d.availability, d.base_delta_role, u.detail_ref, u.contribution_id, u.source_cut_position_kind, u.source_cut_item_id, d.ref_item_sequence
FROM context_assembly_selection_uses u JOIN context_assembly_selection_descriptions d USING(description_id);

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
    INSERT INTO context_assembly_selection_uses(assembly_id, plan_ordinal, included, detail_ref, contribution_id, source_cut_position_kind, source_cut_item_id, description_id)
    VALUES (NEW.assembly_id, NEW.plan_ordinal, NEW.included, NEW.detail_ref, NEW.contribution_id, NEW.source_cut_position_kind, NEW.source_cut_item_id, (SELECT d.description_id FROM context_assembly_selection_descriptions d WHERE (d.ref_type, d.ref_id, d.ref_thread_id, d.source_revision, d.content_length, d.content_hash, d.visibility, d.protection, d.availability, d.base_delta_role, d.ref_item_sequence) IS (NEW.ref_type, NEW.ref_id, NEW.ref_thread_id, NEW.source_revision, NEW.content_length, NEW.content_hash, NEW.visibility, NEW.protection, NEW.availability, NEW.base_delta_role, NEW.ref_item_sequence)));
END;

CREATE TRIGGER context_assembly_selections_release_detail INSTEAD OF UPDATE OF detail_ref ON context_assembly_selections
BEGIN
    SELECT RAISE(ABORT,'assembly selection detail can only be released') WHERE NEW.detail_ref IS NOT NULL;
    UPDATE context_assembly_selection_uses SET detail_ref=NULL
    WHERE assembly_id=OLD.assembly_id AND plan_ordinal=OLD.plan_ordinal;
END;

ALTER TABLE context_assembly_contributions RENAME TO old_assembly_contributions;

CREATE TABLE context_assembly_contribution_descriptions (
    description_id INTEGER PRIMARY KEY,
    contribution_id TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    source_revision TEXT NOT NULL,
    content_hash TEXT,
    content_length INTEGER,
    request_only INTEGER NOT NULL,
    contribution_kind TEXT NOT NULL DEFAULT 'prompt',
    visibility TEXT NOT NULL DEFAULT 'internal',
    protection TEXT NOT NULL DEFAULT 'public',
    binding_manifest_json TEXT NOT NULL CHECK(
        json_valid(binding_manifest_json)
        AND json_type(binding_manifest_json, '$.extensions') IS 'object'
        AND json_type(binding_manifest_json, '$.source_binding') IS NOT NULL
        AND json_type(binding_manifest_json, '$.source_binding') IN ('object', 'null')
        AND json_type(binding_manifest_json, '$.root_placement') IS 'text'
        AND json_extract(binding_manifest_json, '$.root_placement') IN ('root_eligible', 'tail_only')
    ),
    CHECK(content_hash IS NOT NULL)
);
CREATE TABLE context_assembly_contribution_uses (
    assembly_id TEXT NOT NULL,
    contribution_ordinal INTEGER NOT NULL,
    description_id INTEGER NOT NULL REFERENCES context_assembly_contribution_descriptions(description_id),
    PRIMARY KEY(assembly_id,contribution_ordinal)
) WITHOUT ROWID;
CREATE INDEX context_assembly_contribution_uses_description ON context_assembly_contribution_uses(description_id,assembly_id);
CREATE INDEX context_assembly_contribution_descriptions_revision ON context_assembly_contribution_descriptions(contribution_id,source_revision);
CREATE INDEX context_assembly_contribution_descriptions_source ON context_assembly_contribution_descriptions(
    json_extract(binding_manifest_json,'$.source_binding.source_ref'),source_revision
);
CREATE INDEX context_assembly_contribution_descriptions_summary ON context_assembly_contribution_descriptions(
    json_extract(binding_manifest_json,'$.source_binding.summary_result_ref')
);

INSERT INTO context_assembly_contribution_descriptions(contribution_id, source_kind, source_revision, content_hash, content_length, request_only, contribution_kind, visibility, protection, binding_manifest_json)
SELECT DISTINCT contribution_id, source_kind, source_revision, content_hash, content_length, request_only, contribution_kind, visibility, protection, binding_manifest_json FROM old_assembly_contributions;
INSERT INTO context_assembly_contribution_uses(assembly_id, contribution_ordinal, description_id)
SELECT o.assembly_id, o.contribution_ordinal,d.description_id FROM old_assembly_contributions o
LEFT JOIN context_assembly_contribution_descriptions d ON (d.contribution_id, d.source_kind, d.source_revision, d.content_hash, d.content_length, d.request_only, d.contribution_kind, d.visibility, d.protection, d.binding_manifest_json) IS (o.contribution_id, o.source_kind, o.source_revision, o.content_hash, o.content_length, o.request_only, o.contribution_kind, o.visibility, o.protection, o.binding_manifest_json);
DROP TABLE old_assembly_contributions;

CREATE VIEW context_assembly_contributions AS
SELECT u.assembly_id, u.contribution_ordinal, d.contribution_id, d.source_kind, d.source_revision, d.content_hash, d.content_length, d.request_only, d.contribution_kind, d.visibility, d.protection, d.binding_manifest_json
FROM context_assembly_contribution_uses u JOIN context_assembly_contribution_descriptions d USING(description_id);

CREATE TRIGGER context_assembly_contributions_insert INSTEAD OF INSERT ON context_assembly_contributions BEGIN
    SELECT RAISE(ABORT,'duplicate assembly contribution identity') WHERE EXISTS (
        SELECT 1 FROM context_assembly_contribution_descriptions d
        CROSS JOIN context_assembly_contribution_uses u USING(description_id)
        WHERE d.contribution_id=NEW.contribution_id AND u.assembly_id=NEW.assembly_id
    );
    INSERT INTO context_assembly_contribution_descriptions(contribution_id, source_kind, source_revision, content_hash, content_length, request_only, contribution_kind, visibility, protection, binding_manifest_json)
    SELECT NEW.contribution_id, NEW.source_kind, NEW.source_revision, NEW.content_hash, NEW.content_length, NEW.request_only, NEW.contribution_kind, NEW.visibility, NEW.protection, NEW.binding_manifest_json
    WHERE NOT EXISTS (SELECT 1 FROM context_assembly_contribution_descriptions d WHERE (d.contribution_id, d.source_kind, d.source_revision, d.content_hash, d.content_length, d.request_only, d.contribution_kind, d.visibility, d.protection, d.binding_manifest_json) IS (NEW.contribution_id, NEW.source_kind, NEW.source_revision, NEW.content_hash, NEW.content_length, NEW.request_only, NEW.contribution_kind, NEW.visibility, NEW.protection, NEW.binding_manifest_json));
    INSERT INTO context_assembly_contribution_uses(assembly_id, contribution_ordinal, description_id)
    VALUES (NEW.assembly_id, NEW.contribution_ordinal, (SELECT d.description_id FROM context_assembly_contribution_descriptions d WHERE (d.contribution_id, d.source_kind, d.source_revision, d.content_hash, d.content_length, d.request_only, d.contribution_kind, d.visibility, d.protection, d.binding_manifest_json) IS (NEW.contribution_id, NEW.source_kind, NEW.source_revision, NEW.content_hash, NEW.content_length, NEW.request_only, NEW.contribution_kind, NEW.visibility, NEW.protection, NEW.binding_manifest_json)));
END;
