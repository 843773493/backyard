"""工具最近五轮仅保留计数，当前轮仍可查看完整证据。"""

from pathlib import Path

from app.tool_testing.store import ToolTestStore


def test_six_runs_keep_only_five_summaries_across_reopen(tmp_path: Path) -> None:
    root = tmp_path / "workspace-a"
    store = ToolTestStore(root=root)
    for index in range(1, 7):
        store.reset_tool("apply_patch")
        run_id = f"run_{index}"
        attempt = store.prepare_attempt_dir(tool_name="apply_patch", run_id=run_id, attempt_id="first")
        (attempt / "response.json").write_text('{"text":"private-output"}', encoding="utf-8")
        status = "running" if index == 6 else "completed"
        store.write_run(run_id, {
            "run_id": run_id, "tool_name": "apply_patch", "created_at": f"2026-01-0{index}T00:00:00Z",
            "status": status, "attempts": [{"detail": "private-output"}], "models": [{
                "model_ref": {"provider_id": "primary", "model_id": "default"}, "status": status,
                "completed": 2, "total": 3 if index == 6 else 2, "passed": 1, "model_calls": 4,
                "transient_retries": 2,
            }, {
                "model_ref": {"provider_id": "primary", "model_id": "waiting"}, "status": "queued",
                "completed": 0, "total": 1, "passed": 0,
            }],
        })
    reopened = ToolTestStore(root=root)
    rows = reopened.history("apply_patch").items
    assert [item.run_id for item in rows] == ["run_6", "run_5", "run_4", "run_3", "run_2"]
    assert rows[0].status == "running"
    assert [model.success_rate for model in rows[0].models] == [50, None]
    assert not reopened.history("edit_file").items
    assert not ToolTestStore(root=tmp_path / "workspace-b").history("apply_patch").items
    assert list(root.rglob("response.json")) == [attempt / "response.json"]
    assert "private-output" not in (root / "apply_patch.history.json").read_text(encoding="utf-8")
