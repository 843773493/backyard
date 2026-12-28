-- SQLite 的有序主键承载不可变选段，目录只追加。每份采用冻结自己的截止位置和成员数。
CREATE TABLE context_range_segments (
    directory INTEGER NOT NULL,
    plan_ordinal INTEGER NOT NULL CHECK(plan_ordinal>=0),
    context_start INTEGER NOT NULL CHECK(context_start>=0),
    member_count INTEGER NOT NULL CHECK(member_count>0),
    run_length INTEGER NOT NULL CHECK(run_length>0 AND member_count%run_length=0),
    gap_length INTEGER NOT NULL CHECK(gap_length>=0 AND (gap_length=0)=(member_count=run_length)),
    PRIMARY KEY(directory,plan_ordinal)
) WITHOUT ROWID, STRICT;

CREATE INDEX context_range_lookup ON context_range_segments(directory,context_start);
CREATE TABLE context_range_roots (
    seal_sequence INTEGER PRIMARY KEY REFERENCES context_assemblies(seal_sequence) ON DELETE CASCADE,
    directory INTEGER NOT NULL,
    prefix_end INTEGER NOT NULL CHECK(prefix_end>0),
    max_span INTEGER NOT NULL CHECK(max_span>0),
    selected_count INTEGER NOT NULL CHECK(selected_count>0 AND selected_count<=prefix_end)
) STRICT;
CREATE INDEX context_range_owners ON context_range_roots(directory,prefix_end);

CREATE VIEW context_assembly_all_ranges AS
-- 两侧列亲和性必须一致，避免 SQLite 把整个 Thread 的所有目录物化后再筛选。
SELECT *,CAST(member_count+(member_count/run_length-1)*gap_length AS INTEGER) AS max_span FROM context_assembly_ranges
UNION ALL
SELECT root.seal_sequence,r.plan_ordinal,r.context_start,r.member_count,r.run_length,r.gap_length,root.max_span
FROM context_range_roots root CROSS JOIN context_range_segments r INDEXED BY context_range_lookup
WHERE r.directory=root.directory AND r.plan_ordinal<root.prefix_end;

DROP VIEW context_assembly_range_members;
CREATE VIEW context_assembly_range_members AS
SELECT r.seal_sequence,m.block_id,m.item_sequence,
       r.plan_ordinal+(m.context_ordinal-r.context_start)
         -(m.context_ordinal-r.context_start)/(r.run_length+r.gap_length)*r.gap_length AS plan_ordinal
-- 以当前视图块或待反查的 Item 为起点，最长跨度限定检索窗口。乱序和跳项仍按原段验证。
FROM context_membership_items m CROSS JOIN context_assembly_all_ranges r
  ON r.context_start>m.context_ordinal-r.max_span AND r.context_start<=m.context_ordinal
 AND m.context_ordinal<r.context_start+r.member_count+(r.member_count/r.run_length-1)*r.gap_length
 AND (m.context_ordinal-r.context_start)%(r.run_length+r.gap_length)<r.run_length
WHERE m.visible=1 AND m.context_selected=1 AND m.source_kind='canonical';

CREATE TRIGGER retire_range_root AFTER UPDATE OF replay_retired_at ON context_assemblies
WHEN NEW.replay_retired_at IS NOT NULL BEGIN
    DELETE FROM context_range_roots WHERE seal_sequence=OLD.seal_sequence;
END;
CREATE TRIGGER release_range_root AFTER DELETE ON context_range_roots
WHEN NOT EXISTS (SELECT 1 FROM context_range_roots WHERE directory=OLD.directory AND prefix_end>=OLD.prefix_end)
BEGIN
    DELETE FROM context_range_segments WHERE directory=OLD.directory AND plan_ordinal>=COALESCE(
        (SELECT MAX(prefix_end) FROM context_range_roots WHERE directory=OLD.directory),0);
END;
CREATE TRIGGER immutable_range_root BEFORE UPDATE ON context_range_roots BEGIN
    SELECT RAISE(ABORT,'frozen range root');
END;
CREATE TRIGGER immutable_range_segment BEFORE UPDATE ON context_range_segments BEGIN
    SELECT RAISE(ABORT,'frozen range segment');
END;
CREATE TRIGGER preserve_range_segment BEFORE DELETE ON context_range_segments
WHEN EXISTS (SELECT 1 FROM context_range_roots WHERE directory=OLD.directory AND prefix_end>OLD.plan_ordinal)
BEGIN
    SELECT RAISE(ABORT,'referenced range segment');
END;
CREATE TRIGGER append_range_segment BEFORE INSERT ON context_range_segments
WHEN EXISTS (SELECT 1 FROM context_range_roots WHERE directory=NEW.directory AND prefix_end>NEW.plan_ordinal)
BEGIN
    SELECT RAISE(ABORT,'overlapping range segment');
END;
