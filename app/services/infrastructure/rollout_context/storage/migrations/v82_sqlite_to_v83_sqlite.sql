CREATE TABLE item_tool_output_refs (
    item_id TEXT PRIMARY KEY REFERENCES item_catalog(item_id) ON DELETE CASCADE,
    uri TEXT NOT NULL,
    byte_count INTEGER NOT NULL CHECK(byte_count >= 0),
    sha256 TEXT NOT NULL CHECK(length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*')
) WITHOUT ROWID;
