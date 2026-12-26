"""在启动升级的停写边界调用本次发行的浏览器检查点 owner。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from backyard_process_runtime import process_supervisor_path, spawn_owned_process

from app.core.distribution_identity import MANIFEST_ENV
from app.core.workspace_identity import read_workspace_id, workspace_identity_path


def has_browser_checkpoints(workspace_root: Path) -> bool:
    metadata = workspace_root / ".bkyd"
    state = metadata / "browser-manager"
    if metadata.is_symlink() or state.is_symlink():
        raise ValueError(f"浏览器工作区元数据不能是链接，保留原件: {workspace_root}")
    directory = state / "checkpoints"
    if directory.is_symlink():
        raise ValueError(f"浏览器检查点目录不能是链接，保留原件: {directory}")
    if not directory.exists():
        return False
    records = state / "browsers.json"
    if records.is_symlink():
        raise ValueError(f"浏览器运行记录不能是链接，保留原件: {records}")
    if records.is_file():
        payload = json.loads(records.read_bytes())
        if "checkpoint_format" in payload:
            if payload["checkpoint_format"] != "BCP2":
                raise ValueError(f"浏览器检查点格式声明不受支持，保留原件: {records}")
            return False
    for file in directory.iterdir():
        if file.name.startswith("browser_") and file.suffix == ".json":
            if file.is_symlink() or not file.is_file():
                raise ValueError(f"浏览器检查点不是普通文件，保留原件: {file}")
            with file.open("rb") as stream:
                if stream.read(4) != b"BCP2":
                    return True
    return False


def migrate_browser_checkpoints(
    *, workspace_root: Path, gateway_id: str, project_root: Path, source_version: str | None, preview: bool,
    proof: dict[Path, str],
) -> dict[str, object] | None:
    state = workspace_root / ".bkyd/browser-manager"
    node = os.environ.get("BACKYARD_NODE_BIN")
    if not node and not os.environ.get(MANIFEST_ENV):
        node = shutil.which("node")
    if not node or not Path(node).is_absolute():
        raise ValueError("浏览器检查点迁移需要目标运行时的绝对 BACKYARD_NODE_BIN")
    payload = {
        "workspaceRoot": str(workspace_root), "stateDir": str(state), "workspaceId": read_workspace_id(workspace_root),
        "identityFile": str(workspace_identity_path(workspace_root)), "gatewayId": gateway_id,
        "sourceVersion": source_version, "preview": preview,
        "expectedProof": None if preview else proof[workspace_root],
    }
    entry = project_root / "plugins/developer-tools/src/browser/server/migrations/v1_json_to_v2_bcp.js"
    child = spawn_owned_process(
        process_supervisor_path(project_root), [node, str(entry)], cwd=project_root,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    status, output, diagnostics = child.capture(timeout=180, stdin=json.dumps(payload).encode())
    if status:
        raise ValueError(f"浏览器检查点迁移失败，工作区 {workspace_root}: {diagnostics.decode('utf-8', 'replace').strip()}")
    report = json.loads(output)
    if not report["count"]:
        raise ValueError(f"发现无法识别的浏览器检查点，保留原件: {workspace_root}")
    if preview:
        proof[workspace_root] = report.pop("proof")
    return report
