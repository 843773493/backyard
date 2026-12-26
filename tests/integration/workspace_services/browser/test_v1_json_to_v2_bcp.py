"""从 1.0.23 Insiders 的冻结普通浏览器格式，经实际 Python 维护与 Node owner 转换。"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.workspace_identity import load_or_create_workspace_id
from app.gateway.credentials import load_or_create_gateway_id
from configs.backyard import install_user_configuration, main
from configs.maintenance.browser_checkpoints import has_browser_checkpoints


@pytest.fixture
def browser_checkpoint(integration_workspace_root_path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    root = Path(integration_workspace_root_path)
    workspace_id = load_or_create_workspace_id(root)
    node = shutil.which("node")
    assert node
    home = tmp_path / "home"
    gateway = home / "state/gateway"
    monkeypatch.setenv("BACKYARD_HOME", str(home))
    monkeypatch.setenv("BACKYARD_GATEWAY_ROOT", str(gateway))
    monkeypatch.setenv("BACKYARD_NODE_BIN", node)
    install_user_configuration(config_root=home / "config", profile="default", project_root=Path.cwd(), workspace_root=root)
    gateway_id = load_or_create_gateway_id(gateway / "identity.json")
    (gateway / "workspaces.json").write_text(json.dumps({
        "schema_version": 14, "gateway_id": gateway_id, "targets": [{
            "connection_kind": "local", "root_path": str(root), "workspace_id": workspace_id, "gateway_id": gateway_id,
        }],
    }), encoding="utf-8")
    state = root / ".bkyd/browser-manager"
    directory = state / "checkpoints"
    directory.mkdir(parents=True)
    browser_id = f"browser_{uuid4().hex}"
    page_id = f"page_{uuid4().hex}"
    created = "2026-12-24T06:00:00.000Z"
    capabilities = {
        "cookies": True, "local_storage": True, "indexed_db": True, "session_storage": True, "form_values": True,
        "scroll_position": True, "javascript_heap": False, "navigation_history": False, "live_connections": False,
    }
    checkpoint = {
        "version": 1, "browser_id": browser_id, "created_at": created, "active_page_id": page_id,
        "storage_state": {"cookies": [], "origins": [{"origin": "https://example.com", "localStorage": [
            {"name": "session", "value": "synthetic-login-secret"},
        ]}]},
        "pages": [{"page_id": page_id, "title": "示例", "url": "https://example.com/", "requested_url": "https://example.com/",
                   "navigation_error": None, "created_at": created, "scroll_x": 0, "scroll_y": 0, "controls": [],
                   "session_storage": {"available": True, "origin": "https://example.com", "entries": [], "error": None}}],
        "capabilities": capabilities,
    }
    original = (json.dumps(checkpoint, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    file = directory / f"{browser_id}.json"
    file.write_bytes(original)
    record = {
        "browser_id": browser_id, "workspace_id": workspace_id, "transport_owner_revision": 1,
        "status": "running", "reconciliation_status": "verified", "resource_state": "discarded",
        "checkpoint": {"version": 1, "size_bytes": len(original), "created_at": created, "capabilities": capabilities},
    }
    (state / "browsers.json").write_text(json.dumps({
        "schema_version": 2, "workspace_id": workspace_id, "browsers": [record], "updated_at": created,
    }), encoding="utf-8")
    return root, file


def test_migration_rechecks_source_and_only_publishes_ciphertext(
    browser_checkpoint: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root, file = browser_checkpoint
    original = file.read_bytes()

    def migrate(*, preview: bool, source: str | None = "1.0.23-insiders") -> dict[str, object]:
        command = ["configs.backyard", "migrate", "--project-root", str(Path.cwd())]
        if source:
            command.extend(["--credential-source", source])
        if preview:
            command.append("--preview")
        monkeypatch.setattr(sys, "argv", command)
        main()
        output = capsys.readouterr()
        assert "synthetic-login-secret" not in output.out + output.err
        return json.loads(output.out)["upgrades"]["credentials"]["browser_checkpoints"][0]

    assert has_browser_checkpoints(root)
    with pytest.raises(ValueError, match="credential-source"):
        migrate(preview=True, source=None)
    assert migrate(preview=True) == {"state": "migration_required", "count": 1}
    assert file.read_bytes() == original
    assert not (root / ".bkyd/browser-manager/checkpoint.key").exists()
    file.write_bytes(original.replace(b'"version":1', b'"version":8'))
    with pytest.raises(ValueError, match="版本"):
        migrate(preview=False)
    assert not (root / ".bkyd/browser-manager/checkpoint.key").exists()
    file.write_bytes(original)
    assert migrate(preview=False) == {"state": "completed", "count": 1}
    assert not has_browser_checkpoints(root)
    assert file.read_bytes().startswith(b"BCP2")
    assert b"synthetic-login-secret" not in file.read_bytes()
    assert file.with_suffix(".json.v1.bcp").read_bytes() == file.read_bytes()
