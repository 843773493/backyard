"""Linux 原生工作台通过真实 Gateway 显示插件声明和按需截图。"""

import os

from backyard_process_runtime import bounded_command_args

from tests.support.paths import chromium_temporary_environment
from tests.support.plugin_package import install_plugin, write_guide_plugin
from tests.support.workbench.electron_package import (
    electron_service_ports as electron_service_ports,  # noqa: PLC0414
)
from tests.support.workbench.electron_package import (
    packaged_electron as packaged_electron,  # noqa: PLC0414
)
from tests.support.workbench.electron_package import run_electron_process


def test_native_plugin_presentation(request, packaged_electron, workspace_plugin_case):
    client, context, _ = workspace_plugin_case
    gateway_id = client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
    archive = context.artifacts_dir / "guide.zip"
    write_guide_plugin(archive)
    install_plugin(lambda path, body: client.post(path, json=body), gateway_id=gateway_id, path=str(archive))
    runtime = context.runtime_root_for_node(request.node.nodeid)
    # TODO：Bun 的 Electron inspector 握手恢复后统一驱动。
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304",
               "--timeout-seconds", "120", "--", "xvfb-run", "-a", "node",
               str(context.test_file.with_name("plugin_presentation.mjs"))]
    with chromium_temporary_environment(runtime / "native-tmp") as temporary:
        status = run_electron_process(command, cwd=context.project_root,
            log=context.artifacts_dir / "plugin-presentation.log", timeout=135, environment={**os.environ, **temporary,
                "BACKYARD_ELECTRON_EXECUTABLE": str(packaged_electron),
                "BACKYARD_ELECTRON_GATEWAY": str(client.base_url).rstrip("/"),
                "BACKYARD_ELECTRON_GATEWAY_ID": gateway_id,
                "BACKYARD_ELECTRON_RUNTIME": str(runtime), "BACKYARD_ELECTRON_ARTIFACTS": str(context.artifacts_dir),
            })
    assert status == 0, context.artifacts_dir
