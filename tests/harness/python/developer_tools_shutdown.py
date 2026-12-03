"""为独立关闭用例准备同版本的 Terminal／Browser 制品及隔离工作区。"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.harness.python.developer_tools_process import (
    DeveloperToolsPluginProcess,
    start_developer_tools_plugin,
    stop_developer_tools_plugin,
)
from tests.harness.python.run_context import TestRunContext
from tests.support.workspaces import prepare_test_workspace


@pytest.fixture(params=["terminal", "browser"])
def shutdown_plugin(
    request: pytest.FixtureRequest,
    integration_backend_port: int,
    prepared_developer_tools_package: Path,
) -> Iterator[tuple[DeveloperToolsPluginProcess, Path, TestRunContext]]:
    with TestRunContext.from_test_file(request.path) as run:
        root = prepare_test_workspace(
            workspace_root=run.workspace_root,
            template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
            template_items=(),
        )
        plugin = start_developer_tools_plugin(
            plugin_id=request.param,
            backend_port=integration_backend_port,
            workspace_root=str(root),
            artifacts_dir=run.artifacts_dir,
            prepared_package_root=prepared_developer_tools_package,
        )
        run.add_cleanup(f"{plugin.plugin_id} 插件进程", lambda: stop_developer_tools_plugin(plugin))
        yield plugin, root, run
