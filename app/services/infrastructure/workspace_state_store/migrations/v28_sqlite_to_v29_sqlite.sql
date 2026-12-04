CREATE TABLE persistent_task_sessions (
    session_id TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES persistent_tasks(task_id),
    source TEXT NOT NULL CHECK(source IN ('configuration', 'generation')),
    PRIMARY KEY(session_id, task_id, source)
) WITHOUT ROWID;

CREATE INDEX persistent_task_sessions_by_task ON persistent_task_sessions(task_id, source, session_id);

INSERT INTO persistent_task_sessions(session_id, task_id, source)
SELECT json_extract(r.generation_json, '$.session_id'), r.task_id, 'generation'
FROM persistent_task_runs r
WHERE json_extract(r.generation_json, '$.kind') = 'action'
  AND json_extract(r.generation_json, '$.session_id') IS NOT NULL
UNION
SELECT json_extract(output.value, '$.session_id'), r.task_id, 'generation'
FROM persistent_task_runs r JOIN persistent_tasks t USING (task_id)
JOIN json_each(r.generation_json, '$.value.outputs') output
WHERE json_extract(output.value, '$.workspace_id') = t.workspace_id;

CREATE INDEX persistent_task_goal_control_revision ON persistent_tasks(
    workspace_id, owner_session_id, CAST(json_extract(application_json,'$.control_revision') AS INTEGER)
) WHERE application_type='goal';

CREATE INDEX persistent_task_goal_sync_version ON persistent_tasks(
    workspace_id, owner_session_id, CAST(json_extract(application_json,'$.sync_version') AS INTEGER)
) WHERE application_type='goal';
