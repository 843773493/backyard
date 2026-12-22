"""真实 Workbench 文件身份与源码资产的共享装具。"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)


@pytest.fixture
def file_search_web_assets(request: pytest.FixtureRequest) -> Path:
    prepared = os.getenv("BACKYARD_SEARCH_WEB_ASSETS")
    return source_workbench_assets(request, prepared)


@pytest.fixture
def canonical_workspaces(request: pytest.FixtureRequest, integration_workspace_root_path: str,
                         integration_workspace_config_path: str) -> tuple[TestRunContext, list[Path]]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    root = Path(integration_workspace_root_path)
    workspaces = [prepare_default_test_workspace(
        workspace_root=root / name, template_root=context.project_root / "tests/fixtures/workspaces/default_test_workspace",
        fresh_identity=True,
    ) for name in ("A", "B")]
    for index, workspace in enumerate(workspaces):
        install_test_workspace_config(workspace_root=workspace, config_path=Path(integration_workspace_config_path),
                                      schema_path=context.project_root / "configs/workspace_schema.jsonc")
        directory = workspace / "Mixed"
        directory.mkdir()
        # SHA／CAS 使用同一 LF 原始字节，不能由 Windows 文本模式改成 CRLF。
        directory.joinpath("Doc.json").write_bytes(b'{"diskOwner":1}\n' if index == 0 else b'{"otherOwner":2}\n')
    sensitive = workspaces[0] / "Mixed/Sensitive"
    sensitive.mkdir()
    if os.name == "nt":
        command = ["fsutil.exe", "file", "setCaseSensitiveInfo", str(sensitive), "enable"]
        completed = subprocess.run(command, capture_output=True, timeout=15, check=False)
        assert completed.returncode == 0, (command, completed.returncode, completed.stdout, completed.stderr)
    sensitive.joinpath("Case.json").write_bytes(b'{"caseUpper":1}\n')
    sensitive.joinpath("case.json").write_bytes(b'{"caseLower":2}\n')
    assert sorted(item.name for item in sensitive.iterdir()) == ["Case.json", "case.json"]
    workspaces[0].joinpath("Alias").symlink_to(workspaces[0] / "Mixed", target_is_directory=True)
    return context, workspaces


def assert_canonical_result(result_path: Path, workspaces: list[Path]) -> dict[str, object]:
    """Web 与原生容器复用同一业务及磁盘字节验收。"""
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["phase"] == "complete" and result["pageErrors"] == []
    assert result["treeSingleClickPreview"]
    assert result["threeEntriesOneDirtyModel"] and result["directResolverUsesDirtyModel"]
    assert result["completeOwnerIsolation"] and result["logicalLinkIndependent"] and result["mixedSensitivityIndependent"]
    assert result["normalReloadSaved"] and result["restoredConflictPreserved"]
    assert result["caseOnlyRename"] == (os.name == "nt")
    filename = "mIXED/DOC.json" if os.name == "nt" else "Mixed/Doc.json"
    assert workspaces[0].joinpath(filename).read_bytes() == b'{"savedBase":2}\n'
    assert workspaces[1].joinpath("Mixed/Doc.json").read_bytes() == b'{"otherOwner":2}\n'
    return result
