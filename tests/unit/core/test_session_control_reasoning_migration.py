from __future__ import annotations

import sqlite3

from app.core.session_control_store.migrations.v28_sqlite_to_v29_sqlite import (
    upgrade_control_v28,
)


def test_v28_control_gains_reasoning_effort_without_touching_selection(tmp_path) -> None:
    database = tmp_path / "session-control.sqlite"
    connection = sqlite3.connect(database)
    try:
        connection.executescript(
            """
            CREATE TABLE thread_catalog (
                thread_id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                created_at TEXT NOT NULL,
                graph_id TEXT,
                graph_revision INTEGER,
                graph_schema_hash TEXT,
                capability_profile_hash TEXT,
                agent_id TEXT NOT NULL,
                model_plan_id TEXT NOT NULL,
                selection_revision INTEGER NOT NULL DEFAULT 1,
                display_title TEXT
            );
            INSERT INTO thread_catalog (thread_id, kind, created_at, agent_id, model_plan_id, selection_revision)
            VALUES ('thread', 'main', '2026-12-11T00:00:00+00:00', 'agent', 'plan', 3);
            PRAGMA user_version = 28;
            """
        )
        connection.commit()

        upgrade_control_v28(connection)

        assert connection.execute("PRAGMA user_version").fetchone()[0] == 29
        row = connection.execute(
            "SELECT agent_id, model_plan_id, selection_revision, reasoning_effort FROM thread_catalog"
        ).fetchone()
        assert row == ("agent", "plan", 3, None)
    finally:
        connection.close()
