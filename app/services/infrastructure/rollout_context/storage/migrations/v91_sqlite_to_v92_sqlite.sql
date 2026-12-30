CREATE TABLE derived_outputs (
    execution_id TEXT NOT NULL,
    model_call_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK(ordinal > 0),
    output_id TEXT NOT NULL UNIQUE,
    content TEXT NOT NULL,
    PRIMARY KEY(execution_id, model_call_id, ordinal)
) WITHOUT ROWID;
