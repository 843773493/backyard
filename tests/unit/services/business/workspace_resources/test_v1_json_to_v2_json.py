import json

import pytest

from app.core.identifier import create_prefixed_id
from app.core.workspace_identity import load_or_create_workspace_id
from app.services.business.workspace_resources.migrations.v1_json_to_v2_json import (
    upgrade_resource_records,
)
from app.services.business.workspace_resources.records import ResourceRecordStore


@pytest.fixture
def legacy_workspace(tmp_path):
    workspace_id = load_or_create_workspace_id(tmp_path)
    thread = {"session_id": create_prefixed_id("ses"), "thread_id": create_prefixed_id("thr")}
    source = {
        "workspace_id": workspace_id, "source_thread": thread, "retention_scope": "workspace",
        "title": "保留资源", "created_at": "2026-12-31T08:00:00+00:00",
        "updated_at": "2026-12-31T09:00:00+00:00", "owner_revision": 3,
        "thread_associations": [thread], "unattached_since": None, "fork_attachments": {},
    }
    paths = []
    for kind, prefix in (("terminal", "term"), ("browser", "browser")):
        path = tmp_path / ".bkyd" / f"{kind}-resources.json"
        path.write_text(json.dumps({
            "schema_version": 1, "workspace_id": workspace_id,
            "records": [dict(source, resource_id=f"{prefix}_{'3' * 32}")],
        }), encoding="utf-8")
        paths.append(path)
    return tmp_path, workspace_id, thread, paths


def test_preflight_backup_and_cold_reopen(legacy_workspace):
    root, workspace_id, thread, paths = legacy_workspace
    originals = {path: path.read_bytes() for path in paths}
    assert upgrade_resource_records(root, preview=True) == tuple(paths)
    for path in paths:
        assert path.read_bytes() == originals[path]
        assert not path.with_name(f"{path.name}.v1.bak").exists()
    assert upgrade_resource_records(root, preview=False) == tuple(paths)
    for kind, path in zip(("terminal", "browser"), paths, strict=True):
        assert path.with_name(f"{path.name}.v1.bak").read_bytes() == originals[path]
        record, = ResourceRecordStore(workspace_root=root, workspace_id=workspace_id, kind=kind).all()
        assert record.owner_revision == 3 and record.retention_scope == "workspace"
        assert record.source_thread.thread_id == thread["thread_id"]
        assert record.source_thread.session_id == thread["session_id"]
        assert record.creator_kind is None
        assert record.browser_profile == ("isolated" if kind == "browser" else None)
    assert upgrade_resource_records(root, preview=False) == ()


def test_unknown_fork_receipt_preserves_both_sources(legacy_workspace):
    root, _, _, paths = legacy_workspace
    browser = paths[1]
    payload = json.loads(browser.read_bytes())
    payload["records"][0]["fork_attachments"] = {"uncertain": {"state": "dispatching"}}
    browser.write_text(json.dumps(payload), encoding="utf-8")
    originals = {path: path.read_bytes() for path in paths}
    for preview in (True, False):
        with pytest.raises(ValueError, match="未结算的 Fork"):
            upgrade_resource_records(root, preview=preview)
        assert all(path.read_bytes() == originals[path] for path in paths)
