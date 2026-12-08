CREATE TABLE observation_receipts (
    settlement_hash TEXT PRIMARY KEY CHECK (length(settlement_hash) = 64),
    kind TEXT NOT NULL CHECK (kind IN ('timing', 'output', 'adoption')),
    payload_hash TEXT NOT NULL CHECK (length(payload_hash) = 64),
    settled_at_ms INTEGER NOT NULL CHECK (settled_at_ms >= 0)
);
CREATE INDEX observation_receipts_settled
    ON observation_receipts(settled_at_ms, settlement_hash);

CREATE TABLE observation_events (
    observation_hash TEXT PRIMARY KEY
        REFERENCES observation_receipts(settlement_hash) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('timing', 'output', 'adoption')),
    group_hash TEXT NOT NULL CHECK (length(group_hash) = 64),
    observed_at_ms INTEGER NOT NULL CHECK (observed_at_ms >= 0)
);
CREATE INDEX observation_events_group_recent
    ON observation_events(group_hash, observed_at_ms DESC, observation_hash DESC);
CREATE INDEX observation_events_recent
    ON observation_events(observed_at_ms DESC, observation_hash DESC);

CREATE TABLE timing_observations (
    observation_hash TEXT PRIMARY KEY
        REFERENCES observation_events(observation_hash) ON DELETE CASCADE,
    eligible INTEGER NOT NULL CHECK (eligible IN (0, 1)),
    exclusion_reason TEXT,
    growth_fraction REAL,
    growth_tokens INTEGER NOT NULL CHECK (growth_tokens >= 0),
    effective_budget_tokens INTEGER CHECK (effective_budget_tokens > 0),
    idle_fraction REAL NOT NULL CHECK (idle_fraction >= 0 AND idle_fraction <= 1),
    foreground_dispatches INTEGER NOT NULL CHECK (foreground_dispatches >= 0),
    blocked INTEGER NOT NULL CHECK (blocked IN (0, 1)),
    preparation_duration_ms INTEGER NOT NULL CHECK (preparation_duration_ms >= 0),
    generation_duration_ms INTEGER NOT NULL CHECK (generation_duration_ms >= 0),
    foreground_blocked_ms INTEGER NOT NULL CHECK (foreground_blocked_ms >= 0),
    CHECK ((eligible = 1 AND exclusion_reason IS NULL AND growth_fraction IS NOT NULL)
        OR eligible = 0)
);

CREATE TABLE output_observations (
    observation_hash TEXT PRIMARY KEY
        REFERENCES observation_events(observation_hash) ON DELETE CASCADE,
    stage TEXT NOT NULL CHECK (stage IN ('chunk', 'merge')),
    planned_reservation_tokens INTEGER NOT NULL CHECK (planned_reservation_tokens > 0),
    completion TEXT NOT NULL CHECK (completion IN (
        'complete', 'output_limit', 'reasoning_exhausted', 'network_error',
        'rate_limited', 'tool_wait', 'cancelled', 'invalid_result',
        'other_failure', 'unknown'
    )),
    comparable INTEGER NOT NULL CHECK (comparable IN (0, 1)),
    total_output_tokens INTEGER CHECK (total_output_tokens >= 0),
    visible_output_tokens INTEGER CHECK (visible_output_tokens >= 0),
    reasoning_output_tokens INTEGER CHECK (reasoning_output_tokens >= 0)
);

CREATE TABLE adoption_observations (
    observation_hash TEXT PRIMARY KEY
        REFERENCES observation_events(observation_hash) ON DELETE CASCADE,
    policy_snapshot_hash TEXT NOT NULL CHECK (length(policy_snapshot_hash) = 64),
    repeated_tail_tokens INTEGER CHECK (repeated_tail_tokens >= 0),
    before_input_tokens INTEGER CHECK (before_input_tokens >= 0),
    before_cache_read_tokens INTEGER CHECK (before_cache_read_tokens >= 0),
    before_cache_creation_tokens INTEGER CHECK (before_cache_creation_tokens >= 0),
    after_input_tokens INTEGER CHECK (after_input_tokens >= 0),
    after_cache_read_tokens INTEGER CHECK (after_cache_read_tokens >= 0),
    after_cache_creation_tokens INTEGER CHECK (after_cache_creation_tokens >= 0),
    summary_input_tokens INTEGER CHECK (summary_input_tokens >= 0),
    summary_output_tokens INTEGER CHECK (summary_output_tokens >= 0),
    applied_input_fraction REAL CHECK (applied_input_fraction >= 0)
);

CREATE TABLE timing_policy_state (
    group_hash TEXT PRIMARY KEY CHECK (length(group_hash) = 64),
    baseline_prepare_fraction REAL NOT NULL,
    apply_fraction REAL NOT NULL,
    prepare_fraction REAL NOT NULL,
    qualified_sample_count INTEGER NOT NULL CHECK (qualified_sample_count >= 0),
    last_evaluated_sample_count INTEGER NOT NULL CHECK (last_evaluated_sample_count >= 0),
    updated_at_ms INTEGER NOT NULL CHECK (updated_at_ms >= 0),
    CHECK (prepare_fraction < apply_fraction)
);

CREATE TABLE output_policy_state (
    group_hash TEXT PRIMARY KEY CHECK (length(group_hash) = 64),
    stage TEXT NOT NULL CHECK (stage IN ('chunk', 'merge')),
    baseline_reservation_tokens INTEGER NOT NULL CHECK (baseline_reservation_tokens > 0),
    reservation_tokens INTEGER NOT NULL CHECK (reservation_tokens > 0),
    legal_tiers_json TEXT NOT NULL CHECK (json_valid(legal_tiers_json)),
    comparable_sample_count INTEGER NOT NULL CHECK (comparable_sample_count >= 0),
    updated_at_ms INTEGER NOT NULL CHECK (updated_at_ms >= 0)
);

CREATE TABLE catalog_previews (
    preview_id TEXT PRIMARY KEY CHECK (length(preview_id) = 64),
    source_id TEXT NOT NULL,
    catalog_revision TEXT NOT NULL,
    content_hash TEXT NOT NULL CHECK (length(content_hash) = 64),
    payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
    fetched_at_ms INTEGER NOT NULL CHECK (fetched_at_ms >= 0),
    UNIQUE(source_id, catalog_revision, content_hash)
);
CREATE INDEX catalog_previews_recent
    ON catalog_previews(fetched_at_ms DESC, preview_id DESC);

CREATE TABLE catalog_match_previews (
    match_hash TEXT PRIMARY KEY CHECK (length(match_hash) = 64),
    preview_id TEXT NOT NULL REFERENCES catalog_previews(preview_id) ON DELETE CASCADE,
    explicit_apply_fraction REAL,
    matches_json TEXT NOT NULL CHECK (json_valid(matches_json)),
    created_at_ms INTEGER NOT NULL CHECK (created_at_ms >= 0)
);
CREATE INDEX catalog_match_previews_recent
    ON catalog_match_previews(created_at_ms DESC, match_hash DESC);

CREATE TABLE catalog_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    generation INTEGER NOT NULL CHECK (generation >= 0),
    source_id TEXT,
    catalog_revision TEXT,
    content_hash TEXT CHECK (content_hash IS NULL OR length(content_hash) = 64),
    match_hash TEXT CHECK (match_hash IS NULL OR length(match_hash) = 64),
    adopted_at_ms INTEGER CHECK (adopted_at_ms >= 0),
    CHECK (
        (source_id IS NULL AND catalog_revision IS NULL AND content_hash IS NULL
            AND match_hash IS NULL AND adopted_at_ms IS NULL)
        OR
        (source_id IS NOT NULL AND catalog_revision IS NOT NULL AND content_hash IS NOT NULL
            AND match_hash IS NOT NULL AND adopted_at_ms IS NOT NULL)
    )
);
INSERT INTO catalog_state(id, generation) VALUES (1, 0);

CREATE TABLE adopted_catalog_matches (
    endpoint_hash TEXT PRIMARY KEY CHECK (length(endpoint_hash) = 64),
    entry_id TEXT NOT NULL,
    prepare_fraction REAL NOT NULL,
    apply_fraction REAL NOT NULL,
    output_reservation_tokens INTEGER NOT NULL CHECK (output_reservation_tokens > 0)
);
