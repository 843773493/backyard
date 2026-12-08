"""为终端工作区地址和进程清理场景装配两个独立插件实例。"""

from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path

import pytest

from app.core.workspace_identity import load_or_create_workspace_id
from tests.harness.python.developer_tools_process import (
    DeveloperToolsPluginProcess,
    start_developer_tools_plugin,
    stop_developer_tools_plugin,
)
from tests.harness.python.run_context import TestRunContext
from tests.support.ports import TestFilePorts
from tests.support.workspaces import prepare_test_workspace


@pytest.fixture
def terminal_mounts(
    request: pytest.FixtureRequest, e2e_service_ports: TestFilePorts,
    prepared_developer_tools_package: Path,
) -> Iterator[list[tuple[str, DeveloperToolsPluginProcess, Path]]]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    mounts = []
    with ExitStack() as lifetime:
        for index, name in enumerate(("a", "b")):
            root = context.workspace_root / name
            prepare_test_workspace(
                workspace_root=root,
                template_root=Path.cwd()
                / "tests/fixtures/workspaces/default_test_workspace",
                template_items=(),
            )
            workspace_id = load_or_create_workspace_id(root)
            backend_port = e2e_service_ports.port(40 + index * 2)
            service = start_developer_tools_plugin(
                plugin_id="terminal", backend_port=backend_port, workspace_root=str(root),
                artifacts_dir=context.artifacts_dir,
                prepared_package_root=prepared_developer_tools_package,
            )
            lifetime.callback(stop_developer_tools_plugin, service)
            mounts.append((workspace_id, service, root))
        yield mounts
