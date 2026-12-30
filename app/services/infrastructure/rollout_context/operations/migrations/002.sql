-- 只登记实际外置文件，正文、工具结论和引用仍以所属 Thread 的 Item 为准。
CREATE TABLE output_publications (
    session_id TEXT NOT NULL, thread_id TEXT NOT NULL, execution_id TEXT NOT NULL,
    filename TEXT NOT NULL, sha256 TEXT NOT NULL, locator TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('result','detail','resource')),
    state TEXT NOT NULL CHECK (state IN ('pending','retained','released')),
    staging TEXT NOT NULL, checked_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (session_id,thread_id,filename)
) STRICT, WITHOUT ROWID;
CREATE INDEX output_publications_due ON output_publications(session_id,thread_id,state,checked_at,filename);
