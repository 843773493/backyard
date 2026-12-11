"""工作区升级状态内部路由的投影测试。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from app.api.update_status import workspace_update_status


def _container(tmp_path: Path) -> SimpleNamespace:
    workspace_root = tmp_path / "workspace"
    (workspace_root / ".boxteam" / "sessions").mkdir(parents=True)
    config_path = workspace_root / ".boxteam" / "workspace.jsonc"
    config_path.write_text("{}", encoding="utf-8")
    return SimpleNamespace(
        workspace_id="01a23588-8dd5-71b2-b1f8-bd459aa6f57e",
        workspace_root=workspace_root,
        session_catalog=SimpleNamespace(sessions_root=workspace_root / ".boxteam" / "sessions"),
        config_service=SimpleNamespace(get_snapshot=lambda: SimpleNamespace(source_paths=(config_path,))),
    )


def test_workspace_status_returns_units_with_workspace_identity(tmp_path: Path) -> None:
    response = workspace_update_status(container=_container(tmp_path), request_id="request-1")
    assert response.request_id == "request-1"
    assert response.data is not None
    units = {unit.owner_id: unit for unit in response.data.units}
    assert set(units) == {"workspace_config", "workspace_state", "workspace_files", "compaction_policy", "resource_leases", "attachment_catalog", "session_catalog"}
    # 内部回执必须带上工作区身份，Gateway 汇总时不再自行补造。
    assert all(unit.workspace_id == "01a23588-8dd5-71b2-b1f8-bd459aa6f57e" for unit in units.values())
    assert units["workspace_state"].state == "current"
    assert units["workspace_state"].blocked_by == []
