ALTER TABLE thread_catalog ADD COLUMN reasoning_effort TEXT
    CHECK (reasoning_effort IS NULL OR length(reasoning_effort) > 0);
