"""两侧启动入口不加载对端的服务端实现；跨进程能力继续走 HTTP。"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.harness.python.run_context import TestRunContext


@pytest.mark.parametrize(
    ("module", "forbidden"),
    [
        ("app.main", ("app.gateway",)),
        (
            "app.gateway.main",
            (
                "app.agents",
                "app.api",
                "app.core.session_catalog_store",
                "app.core.session_control_communication_ledger",
                "app.core.session_control_store",
                "app.services.infrastructure.config_service",
                "app.services.infrastructure.workspace_files.filesystem",
                "app.services.infrastructure.workspace_files.paths",
                "app.services.infrastructure.workspace_files.store",
                "app.services.orchestration",
                "configs.maintenance.workspace_identity_commit",
            ),
        ),
    ],
)
def test_entrypoint_does_not_import_peer_runtime(
    request: pytest.FixtureRequest, module: str, forbidden: tuple[str, ...],
) -> None:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    home = context.backyard_home_for_node(request.node.nodeid)
    environment = {**os.environ, "BACKYARD_HOME": str(home), "BACKYARD_GATEWAY_ROOT": str(home / "gateway")}
    result = subprocess.run(
        [
            sys.executable, "-B", "-c",
            """
import importlib
import sys

importlib.import_module(sys.argv[1])
unexpected = sorted(
    name for name in sys.modules
    if any(name == root or name.startswith(root + ".") for root in sys.argv[2:])
)
assert not unexpected, f"{sys.argv[1]} loaded peer modules: {unexpected}"
""",
            module, *forbidden,
        ],
        cwd=context.project_root, env=environment, capture_output=True, text=True, timeout=45, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
